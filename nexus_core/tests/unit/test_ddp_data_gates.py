"""DDP v2.0 資料與閘門：後門封堵、日線、暫時性失敗、可選欄位降級、分級去重。

模擬數據皆為假設值。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from market_analysis import ddp_rules as rules
from market_analysis.ddp_inspector import DDPInspector
from services.market_data_service import YahooRateLimitedError

_FUND = "services.market_data_service.fundamentals.get_pe_ttm_profile"
_MDS = "market_analysis.ddp_inspector.market_data_service"
_LAST = date(2026, 12, 30)
_COLS = pd.to_datetime(
    [
        "2026-10-31",
        "2026-07-31",
        "2026-04-30",
        "2026-01-31",
        "2025-10-31",
        "2025-07-31",
    ]
)


@pytest.fixture(autouse=True)
def _fixed_environment() -> Any:
    from services.market_data_service import fundamentals

    fundamentals._pe_profile_cache.clear()
    fundamentals._pb_history_cache.clear()
    with patch(
        "market_time.get_last_completed_trading_date",
        return_value=_LAST.isoformat(),
    ):
        yield
    fundamentals._pe_profile_cache.clear()
    fundamentals._pb_history_cache.clear()


def _q_inc(extra: bool = True) -> pd.DataFrame:
    rows: Dict[str, List[float]] = {
        "Diluted EPS": [1.5, 1.4, 1.3, 1.2, 1.0, 0.9],
        "Total Revenue": [500.0, 440.0, 430.0, 420.0, 410.0, 400.0],
    }
    if extra:
        rows["Net Income"] = [50.0] * 6
        rows["Gross Profit"] = [300.0, 250.0, 240.0, 230.0, 200.0, 190.0]
        rows["Operating Income"] = [150.0, 110.0, 100.0, 90.0, 80.0, 70.0]
    return pd.DataFrame(rows, index=_COLS).T


def _q_cash(ocf: float = 60.0, fcf: Optional[float] = 40.0) -> pd.DataFrame:
    rows: Dict[str, List[float]] = {"Operating Cash Flow": [ocf] * 5}
    if fcf is not None:
        rows["Free Cash Flow"] = [fcf] * 5
    return pd.DataFrame(rows, index=_COLS[:5]).T


def _daily(
    end: date = _LAST, last_volume: float = 1500.0, rows: int = 220
) -> pd.DataFrame:
    index = pd.bdate_range(end=end, periods=rows)
    return pd.DataFrame(
        {
            "Close": [100.0 + i * 0.5 for i in range(rows)],
            "Volume": [1000.0] * (rows - 1) + [last_volume],
        },
        index=index,
    )


_INFO: Dict[str, Any] = {
    "sector": "Technology",
    "industry": "Software - Infrastructure",
    "forwardPE": 20.0,
    "forwardEps": 13.0,
    "trailingEps": 10.0,
}


_NO_FRAME = object()  # 模擬 call_yf 回傳 None


async def _inspect(
    info: Optional[Dict[str, Any]] = None,
    q_cash: Any = None,
    daily: Optional[pd.DataFrame] = None,
    spy: Optional[pd.DataFrame] = None,
    q_inc: Optional[pd.DataFrame] = None,
    inspector: Optional[DDPInspector] = None,
    profile: Any = (25.0, [40.0] * 12),
    scan: bool = False,
) -> tuple[DDPInspector, Optional[Dict[str, Any]], AsyncMock]:
    insp = inspector or DDPInspector()
    info = dict(_INFO) if info is None else info
    income = _q_inc() if q_inc is None else q_inc
    cash = _q_cash() if q_cash is None else q_cash
    if cash is _NO_FRAME:
        cash = None
    bars = _daily() if daily is None else daily
    spy_bars = _daily(last_volume=1000.0).assign(Close=400.0) if spy is None else spy

    async def fake_call_yf(*_args: Any, **kwargs: Any) -> Any:
        if kwargs.get("_endpoint") == "quarterly_cashflow":
            if isinstance(cash, Exception):
                raise cash
            return cash
        return info, income

    async def fake_history(symbol: str, *_args: Any, **kwargs: Any) -> pd.DataFrame:
        assert kwargs == {"period": "1y"}
        return spy_bars if symbol == "SPY" else bars

    with patch(
        f"{_MDS}.call_yf", new_callable=AsyncMock, side_effect=fake_call_yf
    ) as m_call, patch(
        f"{_MDS}.get_history_df", new_callable=AsyncMock, side_effect=fake_history
    ), patch(_FUND, new_callable=AsyncMock, return_value=profile), patch(
        "market_analysis.ddp_inspector.asyncio.sleep", new_callable=AsyncMock
    ):
        if scan:
            results = await insp.run_scan(["ZZZ"])
            return insp, results[0] if results else None, m_call
        return insp, await insp.inspect_symbol("ZZZ"), m_call


# --- 後門封堵 ---
@pytest.mark.asyncio
async def test_forward_pe_not_below_ttm_fails_despite_positive_ocf() -> None:
    insp, report, _ = await _inspect(info={**_INFO, "forwardPE": 30.0})
    assert report is None
    assert insp.last_fail_reason["ZZZ"] == "未達門檻（Forward P/E ≥ Trailing P/E）"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "Infinity", "NaN", float("nan")])
async def test_missing_or_non_finite_forward_pe_fails(value: Any) -> None:
    insp, report, m_call = await _inspect(info={**_INFO, "forwardPE": value})
    assert report is None
    assert insp.last_fail_reason["ZZZ"] == "資料不足（無 Forward P/E）"
    assert m_call.await_count == 1  # 未抓現金流


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cash", "reason"),
    [
        (_q_cash(ocf=float("nan")), "資料不足（無現金流資料）"),
        (pd.DataFrame(), "資料暫不可用（現金流抓取失敗）"),
        (_q_cash(ocf=0.0), "未達門檻（營業現金流非正）"),
        (_q_cash(ocf=-5.0), "未達門檻（營業現金流非正）"),
    ],
)
async def test_ocf_gate(cash: pd.DataFrame, reason: str) -> None:
    insp, report, _ = await _inspect(q_cash=cash)
    assert report is None
    assert insp.last_fail_reason["ZZZ"] == reason


@pytest.mark.asyncio
async def test_cashflow_one_quarter_behind_fails() -> None:
    """現金流量表落後一季：不可用上一季 OCF 代替最新一季。"""
    behind = pd.DataFrame(
        {"Operating Cash Flow": [60.0] * 5, "Free Cash Flow": [40.0] * 5},
        index=_COLS[1:],
    ).T
    insp, report, _ = await _inspect(q_cash=behind)
    assert report is None
    assert insp.last_fail_reason["ZZZ"] == "資料不足（最新一季現金流尚未公布）"


# --- 日線 ---
@pytest.mark.asyncio
async def test_incomplete_bar_does_not_affect_rvol() -> None:
    partial = pd.DataFrame(
        {"Close": [1.0], "Volume": [5.0]}, index=[pd.Timestamp("2026-12-31")]
    )
    _, report, _ = await _inspect(daily=pd.concat([_daily(), partial]))
    assert report is not None
    assert report["rvol"] == pytest.approx(1.5)
    assert report["technicals"].close == pytest.approx(100.0 + 219 * 0.5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "daily", [pd.DataFrame(), _daily(end=_LAST - timedelta(days=1))]
)
async def test_missing_or_stale_daily_is_watchlist_and_not_memoised(
    daily: pd.DataFrame,
) -> None:
    insp, report, _ = await _inspect(daily=daily, scan=True)
    assert report is not None
    assert report["technicals_ok"] is False
    assert report["tier"] == rules.WATCHLIST
    assert report["rvol"] is None
    assert "日線技術面（缺失或過期）" in report["degraded_fields"]
    assert insp._daily_memo == {}


@pytest.mark.asyncio
async def test_missing_spy_is_flagged_and_not_memoised() -> None:
    insp, report, _ = await _inspect(spy=pd.DataFrame(), scan=True)
    assert report is not None
    assert rules.NOTE_NO_SPY in report["degraded_fields"]
    assert insp._daily_memo == {}


@pytest.mark.asyncio
async def test_memo_key_includes_last_completed_trading_date() -> None:
    insp = DDPInspector()
    _, _, first = await _inspect(inspector=insp, scan=True)
    _, _, second = await _inspect(inspector=insp, scan=True)
    assert first.await_count == 2
    assert second.await_count == 0
    with patch(
        "market_time.get_last_completed_trading_date", return_value="2026-12-31"
    ):
        _, _, third = await _inspect(inspector=insp, scan=True)
    assert third.await_count == 2


# --- 暫時性失敗 ---
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [YahooRateLimitedError("cooldown"), ValueError("x"), pd.DataFrame(), _NO_FRAME],
)
async def test_cashflow_failure_is_transient_and_not_memoised(outcome: Any) -> None:
    insp, report, _ = await _inspect(q_cash=outcome, scan=True)
    assert report is None
    assert insp.last_fail_reason["ZZZ"].startswith("資料暫不可用（")
    assert insp._daily_memo == {}


# --- 回報欄位與降級 ---
@pytest.mark.asyncio
async def test_report_fields() -> None:
    _, report, _ = await _inspect()
    assert report is not None
    assert report["tier"] == rules.ACTIONABLE
    assert report["forward_pe"] == 20.0
    assert report["pe_percentile_rank"] == 0.0
    assert report["forward_eps_growth"] == pytest.approx(0.3)
    assert report["peg"] == pytest.approx(20.0 / 30.0)
    assert report["eps_yoy_basis"] == "稀釋 EPS YoY"
    assert report["basis_mismatch"] is False
    # 營收 YoY ＋ 近四季 FCF 利潤率（160 / 1790）
    assert report["rule_of_40"] == pytest.approx(90.0 / 410.0 + 160.0 / 1790.0)
    assert report["score_components"]["品質"] == 15.0
    assert report["is_cyclical"] is False


@pytest.mark.asyncio
async def test_all_optional_fields_missing() -> None:
    info = {"forwardPE": 20.0, "priceToBook": "Infinity"}
    cash = _q_cash(fcf=None)
    _, report, _ = await _inspect(
        info=info,
        q_inc=_q_inc(extra=False),
        q_cash=cash,
        daily=pd.DataFrame(),
        spy=pd.DataFrame(),
    )
    assert report is not None
    for key in (
        "forward_eps_growth",
        "peg",
        "rule_of_40",
        "price_to_book",
        "price_to_book_rank",
        "ev_to_sales",
        "rvol",
    ):
        assert report[key] is None
    assert report["has_margin_bonus"] is False
    assert "30 日 EPS 上修" in report["degraded_fields"]
    assert "連續兩季雙 Beat" in report["degraded_fields"]


@pytest.mark.asyncio
async def test_price_to_book_rank_uses_cached_history_only() -> None:
    from services.market_data_service import fundamentals

    data = {
        "metric": {"peTTM": 25.0},
        "series": {
            "quarterly": {
                "peTTM": [{"v": 40.0}] * 12,
                "pb": [{"v": float(v)} for v in range(5, 17)],
            }
        },
    }
    with patch.object(fundamentals, "_get_client"), patch.object(
        fundamentals, "_execute_api_call", new_callable=AsyncMock, return_value=data
    ) as m_api:
        assert fundamentals.get_pb_history("ZZZ") == []
        assert await fundamentals.get_pe_ttm_profile("ZZZ") is not None
        assert len(fundamentals.get_pb_history("ZZZ")) == 12
        _, report, _ = await _inspect(info={**_INFO, "priceToBook": 5.0})
        assert m_api.await_count == 1
    assert report is not None
    assert report["price_to_book"] == 5.0
    assert report["price_to_book_rank"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize(("age_days", "fresh"), [(7, True), (8, False)])
async def test_revision_score_freshness(age_days: int, fresh: bool) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from market_analysis.fundamental_pipeline.models import RevisionScoreRecord

    today = datetime.now(ZoneInfo("America/New_York")).date()
    record = RevisionScoreRecord(
        symbol="ZZZ",
        trading_date=(today - timedelta(days=age_days)).isoformat(),
        score_30d=50.0,
        breadth_ratio=None,
        is_pead_aligned=False,
        detail_json="{}",
    )
    with patch(
        "database.fundamental_pipeline.get_latest_revision_score", return_value=record
    ):
        _, report, _ = await _inspect()
    assert report is not None
    assert ("30 日 EPS 上修" not in report["degraded_fields"]) is fresh


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("periods", "revenue_surprise", "expected"),
    [
        (("2026-Q1", "2025-Q4"), 0.02, True),
        (("2026-Q1", "2025-Q4"), -0.02, False),
        (("2026-Q1", "2025-Q4"), None, None),
        (("2026-Q2", "2025-Q4"), 0.02, None),
    ],
)
async def test_double_beat(
    periods: tuple[str, str],
    revenue_surprise: Optional[float],
    expected: Optional[bool],
) -> None:
    from market_analysis.fundamental_pipeline.models import EarningsSurpriseDTO

    records = [
        EarningsSurpriseDTO(
            symbol="ZZZ",
            fiscal_period=period,
            eps_surprise_pct=0.05,
            revenue_surprise_pct=revenue_surprise,
        )
        for period in periods
    ]
    with patch(
        "database.fundamental_pipeline.get_recent_processed_earnings_surprises",
        return_value=records,
    ), patch(
        "database.fundamental_pipeline.get_latest_earnings_surprise",
        return_value=records[0],
    ):
        assert await DDPInspector()._double_beat("ZZZ") is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PENDING", "FAILED"])
async def test_double_beat_requires_latest_quarter_processed(
    db_conn: Any, status: str
) -> None:
    from database.fundamental_pipeline import save_earnings_surprises
    from market_analysis.fundamental_pipeline.models import (
        EarningsSurpriseDTO,
        EarningsSurpriseStatus,
    )

    def record(
        period: str, state: EarningsSurpriseStatus = "PROCESSED"
    ) -> EarningsSurpriseDTO:
        return EarningsSurpriseDTO(
            symbol="BEAT",
            fiscal_period=period,
            eps_surprise_pct=0.05,
            revenue_surprise_pct=0.02,
            status=state,
        )

    await save_earnings_surprises([record("2025-Q4"), record("2026-Q1")])
    assert await DDPInspector()._double_beat("BEAT") is True
    latest: EarningsSurpriseStatus = "PENDING" if status == "PENDING" else "FAILED"
    await save_earnings_surprises([record("2026-Q2", latest)])
    assert await DDPInspector()._double_beat("BEAT") is None


@pytest.mark.asyncio
async def test_database_errors_degrade_to_none() -> None:
    with patch(
        "database.fundamental_pipeline.get_latest_revision_score",
        side_effect=RuntimeError("db"),
    ), patch(
        "database.fundamental_pipeline.get_recent_processed_earnings_surprises",
        side_effect=RuntimeError("db"),
    ):
        _, report, _ = await _inspect()
    assert report is not None
    assert "30 日 EPS 上修" in report["degraded_fields"]
    assert "連續兩季雙 Beat" in report["degraded_fields"]


@pytest.mark.asyncio
async def test_cycle_peak_is_always_watchlist() -> None:
    info = {
        **_INFO,
        "industry": "Computer Hardware",
        "forwardPE": 8.0,
        "forwardEps": 16.0,
    }
    income = _q_inc()
    income.loc["Diluted EPS"] = [3.0, 2.0, 1.5, 1.2, 1.0, 0.9]
    _, report, _ = await _inspect(info=info, q_inc=income, profile=(16.0, [40.0] * 12))
    assert report is not None
    assert report["penalties"] == {"週期見頂風險": -25.0}
    assert report["confidence_score"] == 75.0
    assert report["tier"] == rules.WATCHLIST
    # 分數與技術面本身已達 ACTIONABLE，僅因週期見頂降為觀察
    assert (
        rules.classify_tier(
            report["technicals"], report["confidence_score"], cycle_peak=False
        )
        == rules.ACTIONABLE
    )


# --- 分級去重 ---
@pytest.mark.asyncio
async def test_record_signal_tier_order(db_conn: Any) -> None:
    insp = DDPInspector()
    report = {
        "symbol": "TIER",
        "current_pe": 15.0,
        "pe_mean_3y": 20.0,
        "eps_growth": 0.5,
        "rev_accel": True,
        "confidence_score": 80.0,
        "fiscal_period": "2026-10-31",
    }
    assert await insp.record_signal(report) is True
    assert await insp.record_signal(report) is False
    assert await insp.record_signal(report, rules.ACTIONABLE_LOCKED) is True
    assert await insp.record_signal(report) is False
    assert await insp.record_signal({**report, "tier": rules.ACTIONABLE}) is True
    for level in (rules.WATCHLIST, rules.ACTIONABLE_LOCKED, rules.ACTIONABLE):
        assert await insp.record_signal(report, level) is False

    other = {**report, "fiscal_period": "2027-01-31"}
    assert await insp.record_signal(other, rules.ACTIONABLE) is True
    assert await insp.record_signal(other, rules.ACTIONABLE_LOCKED) is False
    assert await insp.record_signal(other) is False
    rows = db_conn.execute(
        "SELECT tier FROM ddp_signals WHERE symbol='TIER' ORDER BY id"
    ).fetchall()
    assert [r[0] for r in rows] == [
        rules.WATCHLIST,
        rules.ACTIONABLE_LOCKED,
        rules.ACTIONABLE,
        rules.ACTIONABLE,
    ]
