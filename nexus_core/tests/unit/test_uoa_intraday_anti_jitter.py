"""盤中同合約 UOA BTO/STO 流向翻轉防抖（Anti-Jitter）與全下游消費端過濾測試。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from cogs.embed_builders._x_track_gate import TrackGateInput, _heavy_put_bto_reason
from cogs.trading import push_engine_ch1 as ch1_mod
from cogs.trading.push_engine_ch1 import (
    _extract_sto_put_strikes,
    _has_heavy_put_bto,
)
from database import push_engine_state as push_state
from market_analysis.dynamic_rollover import DynamicRolloverEngine
from market_analysis.dynamic_rollover.left_side_entry import (
    _confirm_left_entry_condition3_no_panic_cliff,
    _confirm_left_entry_condition4_smart_money_absorption,
)
from market_analysis.dynamic_rollover.short_side_entry import (
    _confirm_short_entry_condition3_downside_room,
    _confirm_short_entry_condition4_smart_money_pressure,
)
from market_analysis.dynamic_rollover.structural_signals import (
    _detect_whale_call_bto_block,
    _detect_whale_put_bto_block,
    compute_structural_breakdown_signals_impl,
)
from market_analysis.index_microstructure import detect_uoa_sto_call_physical_cap
from market_analysis.intraday_pipeline import evaluate_advanced_filters
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.sto_cap import StoCapRecord
from market_analysis.sentiment.uoa_detector import (
    _process_uoa_candidate_rows,
    _record_uoa_direction_flip,
    detect_uoa_with_physical_caps,
)
from market_analysis.uoa_telemetry import (
    UOA_DIRECTION_FLIP_TAG,
    UOA_INTRADAY_REF_HINT,
    extract_uoa_direction_side,
    is_uoa_direction_flipped,
)
from market_analysis.wall_break import (
    BarSnapshot,
    OptionsSnapshot,
    WallAnchor,
    classify_wall_break,
    detect_wall_break_triggers,
)
from models.schemas import ScanParams
from services.push_engine_ch1_inputs import Ch1MarketSnapshot
from services.push_engine_ch4_pathc_inputs import parse_new_uoa


def _df_row(
    *,
    strike: float = 100.0,
    opt_type: str = "CALL",
    volume: float = 2000.0,
    oi: float = 500.0,
    last_price: float = 5.1,
    bid: float = 4.9,
    ask: float = 5.1,
    iv: float = 0.35,
) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "strike": strike,
                "option_type": opt_type,
                "volume": volume,
                "openInterest": oi,
                "lastPrice": last_price,
                "bid": bid,
                "ask": ask,
                "impliedVolatility": iv,
            }
        ]
    )


class _MockChain:
    def __init__(self, calls: pd.DataFrame, puts: pd.DataFrame) -> None:
        self.calls = calls
        self.puts = puts


# ── 1. uoa_telemetry helpers ──────────────────────────────────────────────────


def test_uoa_telemetry_constants_and_side_extraction() -> None:
    assert UOA_DIRECTION_FLIP_TAG == "流向翻轉/高雜訊"
    assert UOA_INTRADAY_REF_HINT == "盤中方向僅供參考｜待隔日 OI 確認"

    assert extract_uoa_direction_side("🟢 買入開倉 (BTO - Ask)") == "BTO"
    assert extract_uoa_direction_side("🔴 賣出開倉 (STO - Bid)") == "STO"
    assert extract_uoa_direction_side("bto") == "BTO"
    assert extract_uoa_direction_side("sto") == "STO"
    assert extract_uoa_direction_side("⚖️ MIDPOINT (Cross)") is None
    assert extract_uoa_direction_side(None) is None
    assert extract_uoa_direction_side("") is None


def test_is_uoa_direction_flipped_supports_dict_and_object() -> None:
    assert is_uoa_direction_flipped(None) is False
    assert is_uoa_direction_flipped({"direction_flipped": False}) is False
    assert is_uoa_direction_flipped({"direction_flipped": True}) is True
    assert (
        is_uoa_direction_flipped({"direction_noise_tag": UOA_DIRECTION_FLIP_TAG})
        is True
    )
    assert (
        is_uoa_direction_flipped({"direction_note": f"備註：{UOA_DIRECTION_FLIP_TAG}"})
        is True
    )
    assert (
        is_uoa_direction_flipped({"intent": f"🔥 買入｜⚠️ {UOA_DIRECTION_FLIP_TAG}"})
        is True
    )
    assert is_uoa_direction_flipped(SimpleNamespace(direction_flipped=True)) is True
    assert (
        is_uoa_direction_flipped(
            SimpleNamespace(direction_flipped=False, direction_noise_tag="")
        )
        is False
    )


# ── 2. uoa_detector flip tracking ─────────────────────────────────────────────


def test_same_contract_bto_to_sto_and_sto_to_bto_flag_flip() -> None:
    today = date(2026, 12, 21)
    exp = "2027-01-15"

    # BTO -> STO
    first = _process_uoa_candidate_rows(
        "NVDA",
        exp,
        today,
        _df_row(strike=120.0, opt_type="CALL", last_price=5.1, bid=4.9, ask=5.1),
        1e7,
        115.0,
        5e8,
        trade_date_ny=today,
    )
    assert first[0]["direction_flipped"] is False
    assert first[0]["direction_noise_tag"] == ""
    assert first[0]["direction_unverified"] is True
    assert UOA_DIRECTION_FLIP_TAG not in first[0]["intent"]

    flipped = _process_uoa_candidate_rows(
        "NVDA",
        exp,
        today,
        _df_row(strike=120.0, opt_type="CALL", last_price=4.9, bid=4.9, ask=5.1),
        1e7,
        115.0,
        5e8,
        trade_date_ny=today,
    )
    assert flipped[0]["direction_flipped"] is True
    assert flipped[0]["direction_noise_tag"] == UOA_DIRECTION_FLIP_TAG
    assert flipped[0]["direction_note"] == UOA_DIRECTION_FLIP_TAG
    assert flipped[0]["intent"].count(UOA_DIRECTION_FLIP_TAG) == 1

    # STO -> BTO on a different strike
    sto_first = _process_uoa_candidate_rows(
        "NVDA",
        exp,
        today,
        _df_row(strike=125.0, opt_type="PUT", last_price=4.9, bid=4.9, ask=5.1),
        1e7,
        130.0,
        5e8,
        trade_date_ny=today,
    )
    assert sto_first[0]["direction_flipped"] is False

    bto_flip = _process_uoa_candidate_rows(
        "NVDA",
        exp,
        today,
        _df_row(strike=125.0, opt_type="PUT", last_price=5.1, bid=4.9, ask=5.1),
        1e7,
        130.0,
        5e8,
        trade_date_ny=today,
    )
    assert bto_flip[0]["direction_flipped"] is True
    assert bto_flip[0]["direction_noise_tag"] == UOA_DIRECTION_FLIP_TAG


def test_same_direction_midpoint_next_day_and_other_contract_do_not_flip() -> None:
    day1 = date(2026, 12, 21)
    day2 = date(2026, 12, 22)
    exp1 = "2027-01-15"
    exp2 = "2027-01-22"

    # Repeated BTO -> BTO does not flip
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 200.0, "CALL", "🟢 買入開倉 (BTO - Ask)", trade_date=day1
        )
        is False
    )
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 200.0, "CALL", "🟢 買入開倉 (BTO - Ask)", trade_date=day1
        )
        is False
    )
    # MIDPOINT ignored
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 200.0, "CALL", "⚖️ MIDPOINT (Cross)", trade_date=day1
        )
        is False
    )

    # Repeated STO -> STO does not flip
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 205.0, "CALL", "🔴 賣出開倉 (STO - Bid)", trade_date=day1
        )
        is False
    )
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 205.0, "CALL", "🔴 賣出開倉 (STO - Bid)", trade_date=day1
        )
        is False
    )

    # Different strike / expiry / type on same day does not trigger flip
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 210.0, "CALL", "🔴 賣出開倉 (STO - Bid)", trade_date=day1
        )
        is False
    )
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp2, 200.0, "CALL", "🔴 賣出開倉 (STO - Bid)", trade_date=day1
        )
        is False
    )
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 200.0, "PUT", "🔴 賣出開倉 (STO - Bid)", trade_date=day1
        )
        is False
    )

    # Next US/Eastern trading day resets state (STO on day2 after BTO on day1 -> False)
    assert (
        _record_uoa_direction_flip(
            "AAPL", exp1, 200.0, "CALL", "🔴 賣出開倉 (STO - Bid)", trade_date=day2
        )
        is False
    )


@pytest.mark.asyncio
async def test_detect_uoa_with_physical_caps_excludes_flipped_contract() -> None:
    expiries = ["2027-01-15"]
    quote = {"c": 100.0}

    # Snapshot 1: strike 110 is BTO, strike 115 is STO
    chain_1 = _MockChain(
        pd.DataFrame(
            [
                {
                    "strike": 110.0,
                    "volume": 900.0,
                    "openInterest": 1000.0,
                    "lastPrice": 1.10,
                    "bid": 1.00,
                    "ask": 1.10,
                    "impliedVolatility": 0.3,
                },
                {
                    "strike": 115.0,
                    "volume": 900.0,
                    "openInterest": 1000.0,
                    "lastPrice": 1.00,
                    "bid": 1.00,
                    "ask": 1.10,
                    "impliedVolatility": 0.3,
                },
            ]
        ),
        pd.DataFrame([]),
    )
    # Snapshot 2: strike 110 flips BTO -> STO; strike 115 remains STO
    chain_2 = _MockChain(
        pd.DataFrame(
            [
                {
                    "strike": 110.0,
                    "volume": 950.0,
                    "openInterest": 1000.0,
                    "lastPrice": 1.00,
                    "bid": 1.00,
                    "ask": 1.10,
                    "impliedVolatility": 0.3,
                },
                {
                    "strike": 115.0,
                    "volume": 950.0,
                    "openInterest": 1000.0,
                    "lastPrice": 1.00,
                    "bid": 1.00,
                    "ask": 1.10,
                    "impliedVolatility": 0.3,
                },
            ]
        ),
        pd.DataFrame([]),
    )

    with (
        patch(
            "services.market_data_service.get_all_option_expiries",
            return_value=expiries,
        ),
        patch(
            "services.market_data_service.get_option_chain",
            return_value=chain_1,
        ),
        patch("services.market_data_service.get_quote", return_value=quote),
    ):
        _, caps_1 = await detect_uoa_with_physical_caps("FLIPCAP")
    assert [c["strike"] for c in caps_1] == [115.0]

    with (
        patch(
            "services.market_data_service.get_all_option_expiries",
            return_value=expiries,
        ),
        patch(
            "services.market_data_service.get_option_chain",
            return_value=chain_2,
        ),
        patch("services.market_data_service.get_quote", return_value=quote),
    ):
        _, caps_2 = await detect_uoa_with_physical_caps("FLIPCAP")
    # 110.0 flipped BTO -> STO so excluded; 115.0 stayed STO so kept
    assert [c["strike"] for c in caps_2] == [115.0]


# ── 3. Directional UOA consumers ──────────────────────────────────────────────


def test_x_track_gate_heavy_put_bto_skips_flipped() -> None:
    def _inp(uoa: list[dict[str, Any]]) -> TrackGateInput:
        return TrackGateInput(
            matrix={"W": SimpleNamespace(momentum_value=10.0)},
            squeeze_reason=None,
            catalysts=[],
            gex_stale=False,
            iv_source="LIVE_IV",
            iv_rank=45.0,
            iv_history_count=60,
            iv_history_required=60,
            volume_pcr=0.7,
            priority_basis=None,
            uoa=uoa,
        )

    normal_put_bto = {
        "type": "PUT",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "volume": 6000,
        "level_breached": False,
        "intent": "📉 主動買入 PUT",
    }
    assert _heavy_put_bto_reason(_inp([normal_put_bto])) == "大額 Put BTO 賣壓"

    flipped_put_bto = {**normal_put_bto, "direction_flipped": True}
    assert _heavy_put_bto_reason(_inp([flipped_put_bto])) is None


@pytest.mark.asyncio
async def test_push_engine_ch1_skips_flipped_entries() -> None:
    sto_put = {
        "type": "PUT",
        "action": "🔴 賣出開倉 (STO - Bid)",
        "strike": 95.0,
        "volume": 1000,
    }
    assert _extract_sto_put_strikes([sto_put]) == [95.0]
    assert _extract_sto_put_strikes([{**sto_put, "direction_flipped": True}]) == []

    heavy_put_bto = {
        "type": "PUT",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "volume": 5500,
        "intent": "📉 空頭買入 PUT",
    }
    assert _has_heavy_put_bto([heavy_put_bto]) is True
    assert _has_heavy_put_bto([{**heavy_put_bto, "direction_flipped": True}]) is False

    # _persist_intraday_sto_caps
    host = MagicMock()
    host._in_regular_session.return_value = True
    phases = ch1_mod.Ch1DryRunPhases(host)
    trade_day = date(2026, 12, 2)
    tick = cast(
        Any,
        SimpleNamespace(
            now_et=datetime(2026, 12, 2, 11, 45),
            trade_date=trade_day,
            date_text="2026-12-02",
        ),
    )
    snap = Ch1MarketSnapshot(
        symbol="NVDA",
        now_et=tick.now_et,
        spot=100.0,
        atr_15m=1.0,
        atr_1d=2.0,
        call_wall=110.0,
        put_wall=90.0,
        gex_profile={},
        net_gex=1000.0,
        gex_age_minutes=5.0,
        gex_is_stale=False,
        stock_gamma_flip=95.0,
        structure_invalidation=90.0,
        prev_call_wall=110.0,
        retest_old_wall=None,
        volume_breakout=False,
        momentum=MomentumSnapshot(),
        max_pain=None,
        max_pain_degraded=False,
        earnings_date=None,
        pin_payload_present=False,
        pin=None,
        monthly_target=None,
        data_gaps=(),
    )
    raw_uoa = {
        "physical_cap_strikes": [
            {
                "strike": 112.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-18",
                "dte": 16,
                "sto_dte_bucket": "MIDTERM_TWO_STAGE",
                "volume": 900,
                "oi": 800,
                "ratio": 1.125,
                "direction_flipped": True,
            },
            {
                "strike": 115.0,
                "type": "CALL",
                "action": "STO",
                "expiry": "2026-12-18",
                "dte": 16,
                "sto_dte_bucket": "MIDTERM_TWO_STAGE",
                "volume": 900,
                "oi": 800,
                "ratio": 1.125,
            },
        ]
    }
    saved: list[StoCapRecord] = []

    async def capture_upsert(_mode: str, rec: StoCapRecord) -> None:
        saved.append(rec)

    with patch.object(push_state, "upsert_sto_cap", side_effect=capture_upsert):
        records = await phases._persist_intraday_sto_caps(
            tick, "NVDA", snap, raw_uoa=raw_uoa
        )
    assert [r.strike for r in saved] == [115.0]
    assert [r.strike for r in records] == [115.0]


@pytest.mark.asyncio
async def test_structural_signals_skips_flipped_and_invalidates_cache() -> None:
    whale_put = {
        "type": "PUT",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "strike": 100.0,
        "ratio": 2.0,
        "notional_value": 600_000.0,
    }
    whale_call = {
        "type": "CALL",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "strike": 100.0,
        "ratio": 2.0,
        "notional_value": 600_000.0,
    }
    assert _detect_whale_put_bto_block([whale_put], 100.0) is True
    assert (
        _detect_whale_put_bto_block([{**whale_put, "direction_flipped": True}], 100.0)
        is False
    )

    assert _detect_whale_call_bto_block([whale_call], 100.0) is True
    assert (
        _detect_whale_call_bto_block([{**whale_call, "direction_flipped": True}], 100.0)
        is False
    )

    # Memoization cache invalidates when direction_flipped changes
    engine = DynamicRolloverEngine()
    gex_profile = {"gex_profile": {"95": -1_000_000.0, "110": 1_000_000.0}}
    res_unflipped = await compute_structural_breakdown_signals_impl(
        engine,
        lambda *_a, **_kw: False,
        "NVDA",
        100.0,
        95.0,
        98.0,
        1.0,
        1.0,
        0.0,
        100.0,
        gex_profile,
        "STOCK",
        uoa_list=[whale_put],
    )
    assert res_unflipped[1] is True

    res_flipped = await compute_structural_breakdown_signals_impl(
        engine,
        lambda *_a, **_kw: False,
        "NVDA",
        100.0,
        95.0,
        98.0,
        1.0,
        1.0,
        0.0,
        100.0,
        gex_profile,
        "STOCK",
        uoa_list=[{**whale_put, "direction_flipped": True}],
    )
    assert res_flipped[1] is False


def test_index_microstructure_physical_cap_skips_flipped() -> None:
    sto_call = {
        "type": "CALL",
        "action": "🔴 賣出開倉 (STO - Bid)",
        "strike": 135.0,
        "ratio": 2.5,
        "dte": 7,
    }
    assert detect_uoa_sto_call_physical_cap([sto_call], 125.0) == (True, 135.0)
    assert detect_uoa_sto_call_physical_cap(
        [{**sto_call, "direction_flipped": True}], 125.0
    ) == (False, 0.0)


def test_left_side_entry_c3_and_c4_skip_flipped() -> None:
    chase_put = {
        "type": "PUT",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "strike": 85.0,
        "ratio": 1.5,
        "notional_value": 300_000.0,
    }
    gex_data = {"put_wall": 90.0, "gex_profile": {"90": 300_000.0}}
    reasons_unflipped: list[str] = []
    assert (
        _confirm_left_entry_condition3_no_panic_cliff(
            [chase_put], gex_data, 90.0, 95.0, reasons_unflipped
        )
        is False
    )
    reasons_flipped: list[str] = []
    assert (
        _confirm_left_entry_condition3_no_panic_cliff(
            [{**chase_put, "direction_flipped": True}],
            gex_data,
            90.0,
            95.0,
            reasons_flipped,
        )
        is True
    )

    exp_far = (datetime.now().date() + timedelta(days=30)).isoformat()
    put_sto = {
        "type": "PUT",
        "action": "🔴 賣出開倉 (STO - Bid)",
        "expiry": exp_far,
        "strike": 90.0,
        "ratio": 2.0,
        "notional_value": 300_000.0,
    }
    reasons_c4_ok: list[str] = []
    assert (
        _confirm_left_entry_condition4_smart_money_absorption(
            [put_sto], 95.0, reasons_c4_ok
        )
        is True
    )
    reasons_c4_flipped: list[str] = []
    assert (
        _confirm_left_entry_condition4_smart_money_absorption(
            [{**put_sto, "direction_flipped": True}], 95.0, reasons_c4_flipped
        )
        is False
    )


def test_short_side_entry_c3_and_c4_skip_flipped() -> None:
    catch_put_sto = {
        "type": "PUT",
        "action": "🔴 賣出開倉 (STO - Bid)",
        "strike": 95.0,
        "ratio": 2.5,
        "notional_value": 600_000.0,
    }
    gex = {
        "put_wall": 85.0,
        "gex_profile": {"85": -1_000_000.0, "105": 3_000_000.0},
    }
    r_c3_block: list[str] = []
    passed_block, _ = _confirm_short_entry_condition3_downside_room(
        [catch_put_sto], gex, 100.0, 105.0, r_c3_block, atr_15m=0.5, atr_1d=2.0
    )
    assert passed_block is False

    r_c3_flipped: list[str] = []
    passed_flipped, _ = _confirm_short_entry_condition3_downside_room(
        [{**catch_put_sto, "direction_flipped": True}],
        gex,
        100.0,
        105.0,
        r_c3_flipped,
        atr_15m=0.5,
        atr_1d=2.0,
    )
    assert passed_flipped is True

    exp_far = (datetime.now().date() + timedelta(days=30)).isoformat()
    put_bto = {
        "type": "PUT",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "expiry": exp_far,
        "strike": 95.0,
        "ratio": 2.5,
        "notional_value": 600_000.0,
    }
    r_c4_ok: list[str] = []
    assert (
        _confirm_short_entry_condition4_smart_money_pressure([put_bto], 100.0, r_c4_ok)
        is True
    )
    r_c4_flipped: list[str] = []
    assert (
        _confirm_short_entry_condition4_smart_money_pressure(
            [{**put_bto, "direction_flipped": True}], 100.0, r_c4_flipped
        )
        is False
    )


def test_wall_break_gate_flow_skips_flipped() -> None:
    t = datetime(2026, 10, 29, 10, 0)
    bar = BarSnapshot(
        bar_time=t,
        open=101.0,
        high=None,
        low=None,
        close=103.0,
        volume=200.0,
        avg_volume_20=100.0,
        tod_avg_volume=100.0,
        atr_15m=2.0,
        projected_day_volume=200.0,
        daily_volume_sma20=100.0,
    )
    trig = detect_wall_break_triggers(WallAnchor("2026-10-28", 100.0, None), bar)[0]

    normal_res = classify_wall_break(
        trig,
        bar,
        OptionsSnapshot(
            gex_profile={100.0: 5.0},
            skew_percentile=30.0,
            skew_is_fallback=False,
            uoa=[{"type": "CALL", "action": "BTO", "strike": 105.0}],
        ),
    )
    flow_normal = next(g for g in normal_res.gates if g.key == "flow")
    assert flow_normal.status == "PASS"

    flipped_res = classify_wall_break(
        trig,
        bar,
        OptionsSnapshot(
            gex_profile={100.0: 5.0},
            skew_percentile=30.0,
            skew_is_fallback=False,
            uoa=[
                {
                    "type": "CALL",
                    "action": "BTO",
                    "strike": 105.0,
                    "direction_flipped": True,
                }
            ],
        ),
    )
    flow_flipped = next(g for g in flipped_res.gates if g.key == "flow")
    assert flow_flipped.status == "UNKNOWN"


def test_skew_commentary_evaluate_advanced_filters_skips_flipped() -> None:
    metrics = SimpleNamespace(
        squeeze_status=False,
        squeeze_momentum=0.0,
        current_price=100.0,
    )
    params = ScanParams(min_net_uoa_delta=0.5)
    entry = {"trade_type": "SWEEP", "delta": 0.75, "intent": "一般買盤", "dte": 14}

    passed, _ = evaluate_advanced_filters(metrics, {}, [entry], params)
    assert passed is True

    passed_flipped, _ = evaluate_advanced_filters(
        metrics, {}, [{**entry, "direction_flipped": True}], params
    )
    assert passed_flipped is False


def test_push_engine_ch4_pathc_parse_new_uoa_skips_flipped() -> None:
    today = date(2026, 12, 21)
    call_bto = {
        "type": "CALL",
        "action": "🟢 買入開倉 (BTO - Ask)",
        "expiry": "2027-01-15",
        "strike": 150.0,
    }
    assert parse_new_uoa([call_bto], today) == (True, 25)
    assert parse_new_uoa([{**call_bto, "direction_flipped": True}], today) == (
        False,
        None,
    )
