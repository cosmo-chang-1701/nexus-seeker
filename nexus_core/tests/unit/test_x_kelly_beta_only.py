"""/x 賣 Put 曝險上限：只用 β 加權 Delta（無 IV 比、無 ×1.4），事件與降級為獨立係數。"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

import market_analysis.risk_engine as risk_engine
from cogs.unified_terminal.symbol_deep_dive import nearest_event_tte_hours
from market_analysis.risk_engine import build_macro_context, optimize_position_risk
from models.quant import IVMetrics


def _kw(**over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = dict(
        current_delta=0.0,
        unit_weighted_delta=-3.0,
        user_capital=1_000_000.0,
        spy_price=500.0,
        stock_iv=0.30,
        strategy="STO_PUT",
        macro_data=build_macro_context({"vix": 20.0, "oil": 70.0, "vix_change": 0.0}),
        risk_limit=15.0,
        vix_spot=20.0,
        pcr=0.9,
        skew=0.0,
    )
    kw.update(over)
    return kw


def test_beta_only_ignores_stock_iv() -> None:
    lo = optimize_position_risk(**_kw(stock_iv=0.30), iv_ratio_adjust=False)
    hi = optimize_position_risk(**_kw(stock_iv=0.935), iv_ratio_adjust=False)
    assert lo.suggested_contracts > 0
    assert lo.suggested_contracts == hi.suggested_contracts
    assert lo.unit_adj_delta == hi.unit_adj_delta == 3.0
    for r in (lo, hi):
        assert r.iv_ratio_stock_iv is None
        assert r.iv_ratio_ref_iv is None
        assert r.iv_ratio_ref_source is None


def test_iv_ratio_default_still_distinguishes_iv() -> None:
    lo = optimize_position_risk(**_kw(stock_iv=0.30))
    hi = optimize_position_risk(**_kw(stock_iv=0.935))
    assert lo.suggested_contracts != hi.suggested_contracts
    assert lo.iv_ratio_stock_iv == pytest.approx(0.30)
    assert lo.iv_ratio_ref_source == "VIX"


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"stock_iv": 0.55, "unit_weighted_delta": -7.5},
        {
            "vix_spot": 32.0,
            "macro_data": build_macro_context(
                {"vix": 32.0, "oil": 70.0, "vix_change": 0.0}
            ),
        },
    ],
)
def test_default_matches_explicit_true(over: dict[str, Any]) -> None:
    a = optimize_position_risk(**_kw(**over))
    b = optimize_position_risk(**_kw(**over), iv_ratio_adjust=True)
    assert a == b
    assert a.event_haircut is None and a.degraded_haircut is None


@pytest.mark.parametrize(
    ("over", "contracts", "exposure", "unit"),
    [
        ({}, 66, 14.85, 4.5),
        ({"stock_iv": 0.55, "unit_weighted_delta": -7.5}, 14, 14.44, 20.62),
        ({"stock_iv": 0.935}, 21, 14.73, 14.02),
    ],
)
def test_default_golden_values(
    over: dict[str, Any], contracts: int, exposure: float, unit: float
) -> None:
    """期望值取自修改前的引擎輸出（預設行為逐位元不變）。"""
    r = optimize_position_risk(**_kw(**over))
    assert (r.suggested_contracts, r.exposure_pct, r.unit_adj_delta) == (
        contracts,
        exposure,
        unit,
    )
    assert r.suggested_hedge_spy == 0.0
    assert r.risk_budget_shares == 300.0
    assert r.warnings == []


def test_event_haircut_dynamic() -> None:
    near = optimize_position_risk(**_kw(), iv_ratio_adjust=False, event_tte_hours=29.35)
    far = optimize_position_risk(**_kw(), iv_ratio_adjust=False, event_tte_hours=80.0)
    none = optimize_position_risk(**_kw(), iv_ratio_adjust=False, event_tte_hours=None)
    assert near.event_haircut == pytest.approx(
        round(1 / (1.5 + (72 - 29.35) / 72), 4), abs=1e-4
    )
    assert far.event_haircut is None and none.event_haircut is None
    assert near.suggested_contracts < far.suggested_contracts
    assert far.suggested_contracts == none.suggested_contracts


def test_degraded_haircut() -> None:
    d = optimize_position_risk(
        **_kw(), iv_ratio_adjust=False, data_degraded_reasons=["IV Rank 缺失"]
    )
    ok = optimize_position_risk(**_kw(), iv_ratio_adjust=False)
    assert d.degraded_haircut == risk_engine._DATA_DEGRADED_HAIRCUT == 0.5
    assert ok.degraded_haircut is None


def test_event_haircut_no_new_warnings() -> None:
    a = optimize_position_risk(**_kw(), event_tte_hours=29.35)
    b = optimize_position_risk(**_kw(), event_tte_hours=None)
    assert a.warnings == b.warnings


# ---------------- nearest_event_tte_hours ----------------


def _eco(name: str, tte: float) -> SimpleNamespace:
    return SimpleNamespace(type="ECONOMIC", event=name, tte_hours=tte)


def _earn(tte: float, released: bool = False) -> SimpleNamespace:
    return SimpleNamespace(type="EARNINGS", tte_hours=tte, is_released=released)


def test_nearest_event_basic() -> None:
    cats = [
        _eco("非農就業人數", 29.35),
        _eco("美國CPI年率", 51.85),
        _eco("ISM 製造業", -3.0),
        _earn(5.0, released=True),
    ]
    assert nearest_event_tte_hours(cats) == pytest.approx(29.35)
    assert nearest_event_tte_hours([]) is None
    assert nearest_event_tte_hours(None) is None


def test_nearest_event_ignores_non_key() -> None:
    cats = [
        _eco("JOLTs 職位空缺數", 10.0),
        _eco("密大通膨預期", 12.0),
        _eco("ADP 就業人數 (小非農)", 8.0),
        _eco("失業率", 6.0),
        _eco("非農就業人數", 29.35),
    ]
    assert nearest_event_tte_hours(cats) == pytest.approx(29.35)
    assert nearest_event_tte_hours(cats[:4]) is None


@pytest.mark.parametrize(
    ("name", "counted"),
    [
        ("聯準會利率決策", True),
        ("聯邦基金利率", True),
        ("FOMC 利率決策", True),
        ("Fed Interest Rate Decision", True),
        ("FOMC 利率決策記者會 (鮑爾記者會)", False),
        ("FOMC 會議紀要", False),
        ("聯準會會議紀要", False),
        ("FOMC Meeting Minutes", False),
        ("Real Earnings MoM", False),
        ("核心PCE物價指數", True),
    ],
)
def test_nearest_event_real_names(name: str, counted: bool) -> None:
    got = nearest_event_tte_hours([_eco(name, 11.0)])
    assert got == (11.0 if counted else None)


def test_nearest_event_earnings_and_dict() -> None:
    assert nearest_event_tte_hours([_earn(20.0)]) == 20.0
    assert (
        nearest_event_tte_hours(
            [
                {
                    "type": "ECONOMIC",
                    "event": "Fed Interest Rate Decision",
                    "tte_hours": 9.0,
                }
            ]
        )
        == 9.0
    )


# ---------------- /x 整合（真實引擎） ----------------


async def _run_hub(
    iv: IVMetrics, catalysts: list[Any]
) -> tuple[dict[str, Any], MagicMock]:
    from cogs.unified_terminal.symbol_deep_dive import SymbolDeepDiveMixin

    class _DD(SymbolDeepDiveMixin):
        def __init__(self) -> None:
            self.bot = MagicMock()

    ctx = SimpleNamespace(capital=500_000.0, risk_limit=15.0, cash_reserve=500_000.0)
    idx = pd.date_range("2026-01-01", periods=60, freq="D")
    closes = [100.0 + (i % 7) for i in range(60)]
    raw: dict[str, Any] = {
        "df_spy": pd.DataFrame(
            {"Close": [500.0 + (i % 5) for i in range(60)]}, index=idx
        ),
        "macro_raw": {"vix": 20.0},
        "quote": {"c": 117.0, "d": 0.0, "dp": 0.0, "pc": 117.0},
        "skew_data": {},
        "pcr_data": {"volume_pcr": 0.9},
        "uoa_data": [],
        "sto_physical_cap_strikes": [],
        "max_pain_data": {},
        "iv_metrics": iv,
        "reddit_text": "",
        "poly_markets": [],
        "ddp_report": {},
        "df_hist_1d": pd.DataFrame({"Close": closes}, index=idx),
        "month_max_pains": [],
        "gex_profile_data": None,
        "volume_profile": None,
        "atr_15m": 0.0,
        "session_vwap": 0.0,
        "bar_15m": None,
        "catalysts": catalysts,
    }
    spy_engine = MagicMock(wraps=risk_engine.optimize_position_risk)
    with (
        patch("services.asset_manager.AssetManager.get_assets", return_value=[]),
        patch("market_math.analyze_symbol", new_callable=AsyncMock) as m,
        patch(
            "cogs.unified_terminal.utils.find_matching_polymarket_odds",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "cogs.unified_terminal.utils.calculate_polymarket_weighted_odds",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("database.get_full_user_context", return_value=ctx),
        patch("market_time.is_market_open", return_value=False),
        patch("market_analysis.risk_engine.optimize_position_risk", spy_engine),
    ):
        m.return_value = {"symbol": "WMT", "price": 117.0}
        res = await _DD()._process_symbol_hub_data("WMT", 1, raw)
    return res, spy_engine


def _iv(current_iv: float, loaded: bool) -> IVMetrics:
    return IVMetrics(
        symbol="WMT",
        current_iv=current_iv,
        iv_source="STORED_IV",
        event_loading_applied=loaded,
        hv_20=0.25,
    )


@pytest.mark.asyncio
async def test_hub_event_loading_does_not_change_contracts() -> None:
    a, spy_a = await _run_hub(_iv(1.0274, True), [])
    b, _ = await _run_hub(_iv(0.7339, False), [])
    qa = a["kelly_sizing"].suggested_contracts
    qb = b["kelly_sizing"].suggested_contracts
    assert qa > 0
    assert qa == qb
    assert a["kelly_sizing"].unit_adj_delta == b["kelly_sizing"].unit_adj_delta
    assert spy_a.call_args.kwargs["iv_ratio_adjust"] is False
    assert a["kelly_event_tte_hours"] is None


@pytest.mark.asyncio
async def test_hub_passes_event_tte_and_dynamic_contrast() -> None:
    def cats(tte: float) -> list[Any]:
        return [
            _eco("ADP 就業人數 (小非農)", 8.0),
            _eco("JOLTs 職位空缺數", 10.0),
            _eco("非農就業人數", tte),
            _earn(3.0, released=True),
        ]

    near, spy = await _run_hub(_iv(0.7339, False), cats(29.35))
    far, _ = await _run_hub(_iv(0.7339, False), cats(80.0))
    none, _ = await _run_hub(_iv(0.7339, False), [])
    assert near["kelly_event_tte_hours"] == pytest.approx(29.35)
    assert spy.call_args.kwargs["event_tte_hours"] == pytest.approx(29.35)
    assert near["kelly_sizing"].event_haircut is not None
    assert far["kelly_sizing"].event_haircut is None
    assert far["kelly_event_tte_hours"] == pytest.approx(80.0)
    assert none["kelly_event_tte_hours"] is None
    assert (
        near["kelly_sizing"].suggested_contracts
        < far["kelly_sizing"].suggested_contracts
    )
