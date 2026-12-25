"""進場幾何葉節點與實盤通道的一致性（常數、停損、R/R、失效線、匯入限制）。"""

from __future__ import annotations

import ast
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pytest

from market_analysis.push_engine import channel1_right_side as ch1
from market_analysis.push_engine import channel4_catalyst_rebound as ch4
from market_analysis.push_engine import entry_geometry as eg
from market_analysis.push_engine.ch1_mechanisms import spot_geometry
from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.common import DataQuality, MomentumSnapshot
from market_analysis.push_engine.router import route_regime
from services.push_engine_ch1_inputs import _structure_invalidation

NOW_ET = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
REGIME_A = route_regime(10200.0, 10000.0, 15.0, 0.9, False)

# (spot, atr_15m, invalidation_line, call_wall)
FIXTURES: list[tuple[float, float, Optional[float], float]] = [
    (149.02, 0.96, None, 150.0),  # SPCX
    (200.0, 2.0, None, 220.0),
    (100.2, 0.1, None, 110.0),  # 2.5% = 2.505，HALF_UP 進位
    (99.8, 0.1, None, 101.0),  # 2.5% = 2.495
    (50.0, 1.23, 47.111, 55.0),  # 支撐距離主導
    (100.0, 3.337, 99.0, 100.0),  # ATR 主導、牆在現價
    (100.0, 1.0, 101.0, 130.0),  # 失效線在現價上方：忽略
    (100.0, 1.0, 91.5, 130.0),  # 恰好 8.5%
    (33.33, 0.01, 30.4964, 40.0),  # 量化後邊界
    (100.0, 1.0, 90.0, 130.0),  # 超寬
]


def test_constants_match_live() -> None:
    assert eg.CH1_STOP_ATR15_MULT == ch1.CH1_RISK_ATR15_MULT
    assert eg.CH1_STOP_MIN_PCT == ch1.CH1_RISK_MIN_PCT
    assert eg.CH1_STOP_MAX_PCT == ch1.CH1_RISK_MAX_PCT
    assert eg.CH1_MIN_RR == ch1.CH1_MIN_RR
    assert eg.CH1_MIN_ROOM_PCT == ch1.CH1_WALL_MIN_ROOM_PCT
    assert eg.CH4_STOP_ATR15_MULT == ch4.CH4_STOP_ATR15_MULT
    assert eg.CH4_STOP_MIN_PCT == ch4.CH4_STOP_MIN_PCT
    assert eg.CH4_STOP_MAX_PCT == ch4.CH4_STOP_MAX_PCT
    assert eg.CH4_MIN_RR == ch4.CH4_DUAL_RESONANCE_MIN_RR
    assert eg.CH4_MIN_ROOM_PCT == ch4.CH4_MIN_ROOM_PCT


@pytest.mark.parametrize(("spot", "atr", "line", "wall"), FIXTURES)
def test_ch4_matches_evaluator(
    spot: float, atr: float, line: Optional[float], wall: float
) -> None:
    live = ch4.evaluate_channel4(
        ch4.Ch4Inputs(
            symbol="TEST",
            spot=spot,
            nav=100_000.0,
            atr_15m=atr,
            session_vwap=spot - 1.0,
            stock_gamma_flip=spot - 5.0,
            call_wall=wall,
            near_pos_gex_invalidation_line=line,
            momentum=MomentumSnapshot(
                w=-5.0, d3=-3.0, d=-1.0, m65=0.5, d_color="LightBlue", m15=0.4
            ),
            max_pain=spot,
            earnings_date=date(2027, 1, 20),
            quality=DataQuality(
                max_pain_degraded=False,
                using_cached_data=False,
                gex_age_minutes=5.0,
                micro_15m_available=True,
            ),
            catalyst=ch4.CatalystEvidence(),
            core_index_equity=0.0,
            is_trading_day=lambda d: d.weekday() < 5,
        ),
        REGIME_A,
        NOW_ET,
    )
    leaf = eg.channel_stop_geometry(
        "CH4", spot=spot, atr_15m=atr, invalidation_line=line
    )
    assert leaf is not None
    if live.risk_per_share is None:
        assert leaf.too_wide is True
        assert any("停損寬度" in r for r in live.reasons)
        return
    assert leaf.risk_per_share == live.risk_per_share
    assert leaf.stop_price == pytest.approx(spot - live.risk_per_share)
    assert leaf.too_wide is any("停損寬度" in r for r in live.reasons)
    if not leaf.too_wide:
        ceiling = eg.effective_ceiling(wall, (), spot)
        assert eg.first_wall_rr(spot, leaf.risk_per_share, ceiling) == live.rr


@pytest.mark.parametrize(("spot", "atr", "line", "wall"), FIXTURES)
def test_ch1_matches_spot_geometry(
    spot: float, atr: float, line: Optional[float], wall: float
) -> None:
    inv = spot * 0.97 if line is None else line
    room, risk, rr = spot_geometry(
        spot=spot,
        target=wall,
        atr_15m=atr,
        structure_invalidation=inv,
        risk_atr_mult=ch1.CH1_RISK_ATR15_MULT,
        risk_min_pct=ch1.CH1_RISK_MIN_PCT,
        risk_max_pct=ch1.CH1_RISK_MAX_PCT,
    )
    leaf = eg.channel_stop_geometry(
        "CH1", spot=spot, atr_15m=atr, invalidation_line=inv
    )
    assert leaf is not None
    assert leaf.risk_per_share == risk
    assert eg.room_pct(spot, wall) == room
    assert eg.first_wall_rr(spot, leaf.risk_per_share, wall) == rr


@pytest.mark.parametrize(
    ("profile", "spot", "atr"),
    [
        ({146.0: 2.0e7, 144.0: -1.0e7}, 149.02, 0.96),
        ({147.0: 2.0e7, 148.0: 1.0, 150.0: 5.0}, 149.02, 0.96),
        ({98.0: 1.0}, 100.0, 1.0),
        ({98.01: 1.0}, 100.0, 1.0),
        ({99.0: -1.0, 98.5: 0.0}, 100.0, 1.0),
        ({99.0: 1.0}, 100.0, None),
        ({}, 100.0, 1.0),
    ],
)
def test_near_support_matches_service(
    profile: dict[float, float], spot: float, atr: Optional[float]
) -> None:
    assert eg.near_support_invalidation(profile, spot, atr) == _structure_invalidation(
        profile, spot, atr
    )


def test_leaf_imports_no_forbidden_modules() -> None:
    forbidden = {
        "router",
        "channel1_right_side",
        "channel4_catalyst_rebound",
        "common",
        "index_microstructure",
        "discord",
    }
    tree = ast.parse(Path(eg.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            imported.update((node.module or "").split("."))
            imported.update(alias.name for alias in node.names)
    assert not imported & forbidden
