from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest

import market_time
from market_analysis.sentiment.uoa_detector import (
    detect_uoa,
    detect_uoa_with_physical_caps,
)


class MockChain:
    def __init__(self, calls: Any, puts: Any):
        self.calls = calls
        self.puts = puts


def _make_chain() -> MockChain:
    calls_df = pd.DataFrame(
        [
            {
                # 物理封頂候選：ratio=0.9 (>=0.8), volume=900 (>=500), STO (trade_price==bid)
                "strike": 110.0,
                "volume": 900.0,
                "openInterest": 1000.0,
                "lastPrice": 1.00,
                "bid": 1.00,
                "ask": 1.10,
                "impliedVolatility": 0.3,
            },
            {
                # ratio 未達標 (0.4 < 0.8)，應排除
                "strike": 115.0,
                "volume": 400.0,
                "openInterest": 1000.0,
                "lastPrice": 1.00,
                "bid": 1.00,
                "ask": 1.10,
                "impliedVolatility": 0.3,
            },
            {
                # ratio 達標但方向為 BTO (trade_price==ask)，應排除
                "strike": 120.0,
                "volume": 900.0,
                "openInterest": 1000.0,
                "lastPrice": 1.10,
                "bid": 1.00,
                "ask": 1.10,
                "impliedVolatility": 0.3,
            },
        ]
    )
    puts_df = pd.DataFrame([])
    return MockChain(calls_df, puts_df)


@pytest.mark.asyncio
async def test_detect_uoa_with_physical_caps_filters_ratio_and_direction() -> None:
    """驗證全鏈 STO 物理封頂掃描：僅 ratio>=0.8x 且 volume>=500 且分類為 STO(Bid) 的履約價存活。"""
    expiries = ["2026-08-28"]
    quote = {"c": 100.0}
    mock_chain = _make_chain()

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=expiries
    ), patch(
        "services.market_data_service.get_option_chain", return_value=mock_chain
    ), patch("services.market_data_service.get_quote", return_value=quote):
        top5, physical_caps = await detect_uoa_with_physical_caps("TEST")

    assert len(physical_caps) == 1
    assert physical_caps[0]["strike"] == 110.0
    assert physical_caps[0]["type"] == "CALL"
    assert physical_caps[0]["action"] == "STO"
    assert physical_caps[0]["ratio"] == pytest.approx(0.9)
    assert isinstance(physical_caps[0]["dte"], int)
    assert physical_caps[0]["dte"] >= 0
    assert physical_caps[0]["sto_dte_bucket"] in (
        "WEEKLY_PIN_NOISE",
        "INTRAWEEK_PRESSURE",
        "MIDTERM_TWO_STAGE",
    )


@pytest.mark.asyncio
async def test_detect_uoa_with_physical_caps_tags_dte_buckets() -> None:
    """驗證 physical_cap_strikes 依美東當前日期正確標記 DTE 與三分桶標籤。"""
    today_et = datetime.now(market_time.ny_tz).date()
    exp_pin = (today_et + timedelta(days=1)).isoformat()
    exp_intra = (today_et + timedelta(days=4)).isoformat()
    exp_mid = (today_et + timedelta(days=14)).isoformat()
    expiries = [exp_pin, exp_intra, exp_mid]

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=expiries
    ), patch(
        "services.market_data_service.get_option_chain",
        side_effect=lambda _sym, _exp, **_kw: _make_chain(),
    ), patch("services.market_data_service.get_quote", return_value={"c": 100.0}):
        _, physical_caps = await detect_uoa_with_physical_caps("TEST")

    by_exp = {cap["expiry"]: cap for cap in physical_caps}
    assert by_exp[exp_pin]["dte"] == 1
    assert by_exp[exp_pin]["sto_dte_bucket"] == "WEEKLY_PIN_NOISE"
    assert by_exp[exp_intra]["dte"] == 4
    assert by_exp[exp_intra]["sto_dte_bucket"] == "INTRAWEEK_PRESSURE"
    assert by_exp[exp_mid]["dte"] == 14
    assert by_exp[exp_mid]["sto_dte_bucket"] == "MIDTERM_TWO_STAGE"


@pytest.mark.asyncio
async def test_detect_uoa_with_physical_caps_matches_detect_uoa_top5() -> None:
    """驗證新函式與 detect_uoa() 共用同一次期權鏈抓取後，回傳的前 5 大 UOA 清單一致。"""
    expiries = ["2026-08-28"]
    quote = {"c": 100.0}

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=expiries
    ), patch(
        "services.market_data_service.get_option_chain", return_value=_make_chain()
    ), patch("services.market_data_service.get_quote", return_value=quote):
        legacy_top5 = await detect_uoa("TEST")

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=expiries
    ), patch(
        "services.market_data_service.get_option_chain", return_value=_make_chain()
    ), patch("services.market_data_service.get_quote", return_value=quote):
        new_top5, _ = await detect_uoa_with_physical_caps("TEST")

    assert [item["strike"] for item in legacy_top5] == [
        item["strike"] for item in new_top5
    ]


@pytest.mark.asyncio
async def test_detect_uoa_output_has_delta_and_dte_fields() -> None:
    """驗證 detect_uoa() 輸出 dict 帶有 delta/dte 欄位 (Item 3：UOA 意圖映射重構)。"""
    expiries = ["2026-08-28"]
    quote = {"c": 100.0}

    calls_df = pd.DataFrame(
        [
            {
                "strike": 100.0,
                "volume": 2000.0,
                "openInterest": 100.0,
                "lastPrice": 5.0,
                "bid": 4.9,
                "ask": 5.1,
                "impliedVolatility": 0.35,
            }
        ]
    )
    mock_chain = MockChain(calls_df, pd.DataFrame([]))

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=expiries
    ), patch(
        "services.market_data_service.get_option_chain", return_value=mock_chain
    ), patch("services.market_data_service.get_quote", return_value=quote):
        results = await detect_uoa("TEST")

    assert len(results) == 1
    assert "delta" in results[0]
    assert "dte" in results[0]
    assert isinstance(results[0]["dte"], int)


@pytest.mark.asyncio
async def test_detect_uoa_sorts_by_notional_value_not_volume() -> None:
    """驗證 detect_uoa() 依權利金金額（名目價值）降序排列，而非單純依成交量。

    候選 A：volume=1000, trade_price=0.6 -> 名目價值 $60,000（透過 Sweep 異動門檻入選）
    候選 B：volume=500,  trade_price=5.0 -> 名目價值 $250,000（透過 Whale Block 門檻入選）
    成交量 A > B，但名目價值 B > A，因此正確順序應為 [B, A]。
    """
    expiries = ["2026-08-28"]
    quote = {"c": 100.0}

    calls_df = pd.DataFrame(
        [
            {
                # 候選 A：高量、低單價，成交量最大但名目價值較小
                "strike": 100.0,
                "volume": 1000.0,
                "openInterest": 100.0,  # 1000 > 3x100，觸發 Sweep 異動
                "lastPrice": 0.6,
                "bid": 0.55,
                "ask": 0.65,
                "impliedVolatility": 0.35,
            },
            {
                # 候選 B：量較小但單價高，名目價值最大 ($250,000)
                "strike": 105.0,
                "volume": 500.0,
                "openInterest": 1000.0,  # ratio 不足以觸發 Sweep，改由 Whale Block 門檻入選
                "lastPrice": 5.0,
                "bid": 4.9,
                "ask": 5.1,
                "impliedVolatility": 0.35,
            },
        ]
    )
    mock_chain = MockChain(calls_df, pd.DataFrame([]))

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=expiries
    ), patch(
        "services.market_data_service.get_option_chain", return_value=mock_chain
    ), patch("services.market_data_service.get_quote", return_value=quote):
        results = await detect_uoa("TEST")

    assert len(results) == 2
    assert results[0]["strike"] == 105.0
    assert results[0]["notional_value"] == pytest.approx(250_000.0)
    assert results[1]["strike"] == 100.0
    assert results[1]["notional_value"] == pytest.approx(60_000.0)
    # 若仍依成交量排序，則候選 A (volume=1000) 應排在候選 B (volume=500) 之前，
    # 但此處驗證的是反過來的順序，確保排序依據確實已改為名目價值。
    assert results[0]["volume"] < results[1]["volume"]


@pytest.mark.asyncio
async def test_detect_uoa_paced_ratio_normalizes_by_trading_day_progress() -> None:
    """驗證 paced_ratio = ratio / 交易時段進度：模擬盤中僅過 50% 交易時間，
    paced_ratio 應為原始 ratio 的 2 倍（外推至全天收盤的預估比值）。"""
    expiries = ["2026-08-28"]
    quote = {"c": 100.0}
    calls_df = pd.DataFrame(
        [
            {
                # volume(2000) > 3x OI(100) -> 觸發 Sweep 異動門檻入選
                "strike": 100.0,
                "volume": 2000.0,
                "openInterest": 100.0,
                "lastPrice": 5.0,
                "bid": 4.9,
                "ask": 5.1,
                "impliedVolatility": 0.35,
            }
        ]
    )
    mock_chain = MockChain(calls_df, pd.DataFrame([]))

    with patch(
        "services.market_data_service.get_all_option_expiries", return_value=expiries
    ), patch(
        "services.market_data_service.get_option_chain", return_value=mock_chain
    ), patch("services.market_data_service.get_quote", return_value=quote), patch(
        "market_analysis.sentiment.uoa_detector.market_time.get_trading_day_elapsed_fraction",
        return_value=0.5,
    ):
        results = await detect_uoa("TEST")

    assert len(results) >= 1
    for item in results:
        assert item["paced_ratio"] == pytest.approx(item["ratio"] / 0.5)


def _oi_chain(rows_total: int, rows_with_oi: int, oi_each: float = 100.0) -> MockChain:
    rows = [
        {
            "strike": 100.0 + i,
            "volume": 10.0,
            "openInterest": oi_each if i < rows_with_oi else 0.0,
            "lastPrice": 1.0,
            "bid": 0.9,
            "ask": 1.1,
            "impliedVolatility": 0.3,
        }
        for i in range(rows_total)
    ]
    return MockChain(pd.DataFrame(rows), pd.DataFrame([]))


async def _run_oi(symbol: str, chain: Any, caps: bool = False) -> None:
    with patch(
        "services.market_data_service.get_all_option_expiries",
        return_value=["2026-08-28"],
    ), patch(
        "services.market_data_service.get_option_chain", return_value=chain
    ), patch("services.market_data_service.get_quote", return_value={"c": 100.0}):
        if caps:
            await detect_uoa_with_physical_caps(symbol)
        else:
            await detect_uoa(symbol)


@pytest.mark.asyncio
async def test_oi_missing_all_zero_is_true() -> None:
    from market_analysis.sentiment.uoa_detector import last_chain_oi_missing

    await _run_oi("OIA", _oi_chain(100, 0))
    assert last_chain_oi_missing("OIA") is True


@pytest.mark.asyncio
async def test_oi_missing_overnight_shape_by_row_share() -> None:
    """夜間 NVDA 實測：2/165 列有 OI（ΣOI=32）仍判未就緒（不可用 ΣOI==0）。"""
    from market_analysis.sentiment.uoa_detector import last_chain_oi_missing

    await _run_oi("OIB", _oi_chain(165, 2, oi_each=16.0), caps=True)
    assert last_chain_oi_missing("OIB") is True


@pytest.mark.asyncio
async def test_oi_missing_normal_chain_is_false() -> None:
    from market_analysis.sentiment.uoa_detector import last_chain_oi_missing

    await _run_oi("OIC", _oi_chain(100, 90))
    assert last_chain_oi_missing("OIC") is False


@pytest.mark.asyncio
async def test_oi_missing_none_when_no_expiries_or_zero_spot() -> None:
    from market_analysis.sentiment.uoa_detector import last_chain_oi_missing

    await _run_oi("OID", _oi_chain(100, 0))
    assert last_chain_oi_missing("OID") is True
    with patch("services.market_data_service.get_all_option_expiries", return_value=[]):
        await detect_uoa("OID")
    assert last_chain_oi_missing("OID") is None

    await _run_oi("OID", _oi_chain(100, 0), caps=True)
    assert last_chain_oi_missing("OID") is True
    with patch(
        "services.market_data_service.get_all_option_expiries",
        return_value=["2026-08-28"],
    ), patch("services.market_data_service.get_quote", return_value={"c": 0.0}):
        await detect_uoa_with_physical_caps("OID")
    assert last_chain_oi_missing("OID") is None


@pytest.mark.asyncio
async def test_oi_missing_reset_to_none_on_exception() -> None:
    from market_analysis.sentiment.uoa_detector import last_chain_oi_missing

    await _run_oi("OIE", _oi_chain(100, 0))
    assert last_chain_oi_missing("OIE") is True
    with patch(
        "services.market_data_service.get_all_option_expiries",
        side_effect=RuntimeError("boom"),
    ):
        assert await detect_uoa("OIE") == []
    assert last_chain_oi_missing("OIE") is None

    await _run_oi("OIE", _oi_chain(100, 0), caps=True)
    with patch(
        "market_analysis.sentiment.uoa_detector.market_time.get_trading_day_elapsed_fraction",
        side_effect=RuntimeError("boom"),
    ), patch(
        "services.market_data_service.get_all_option_expiries",
        return_value=["2026-08-28"],
    ), patch(
        "services.market_data_service.get_option_chain", return_value=_oi_chain(10, 0)
    ), patch("services.market_data_service.get_quote", return_value={"c": 100.0}):
        await detect_uoa_with_physical_caps("OIE")
    assert last_chain_oi_missing("OIE") is None


def test_oi_missing_unknown_symbol_is_none() -> None:
    from market_analysis.sentiment.uoa_detector import last_chain_oi_missing

    assert last_chain_oi_missing("NEVER_SEEN") is None
