"""Max Pain 30% 斷路器標示：痛點維持 None（fail-closed），但呈現為「痛點嚴重過熱」。"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from cogs.embed_builders._core import _MAX_TOTAL_LEN
from cogs.embed_builders._x_track_gate import evaluate_track_gate
from cogs.embed_builders.market_embeds import (
    _format_event_max_pain_cell,
    create_max_pain_embed,
)
from cogs.embed_builders.scan_embeds.sentiment_scan import create_sentiment_scan_embed
from market_analysis.sentiment import max_pain as mp_mod
from market_analysis.sentiment.max_pain import (
    _calculate_max_pain_raw,
    _raw_deviation_pct,
    get_unified_max_pain,
)
from market_time import ny_tz
from tests.unit.test_push_engine_ch1_inputs import (  # noqa: F401
    _Env,
    _load,
    env,
)
from tests.unit.test_x_channel_route import MACRO_B, _build, _cap, _gate_input, _pin
from tests.unit.test_x_panel_timeframe_coherence import (
    _render_embed,
    _worst_case_data,
)

EXPIRY = "2099-01-01"
HOT = "痛點嚴重過熱"


# ── get_unified_max_pain ───────────────────────────────────────────────
def _saved_mp(save: AsyncMock) -> float:
    call = save.await_args
    assert call is not None
    return float(call.args[1])


async def _unified(
    spot: float, mp_res: dict[str, Any]
) -> tuple[dict[str, Any], AsyncMock]:
    save = AsyncMock()
    with (
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": spot},
        ),
        patch("database.get_market_cache", return_value=None),
        patch(
            "market_analysis.sentiment.max_pain.fetch_and_calculate_iv_metrics",
            new_callable=AsyncMock,
            return_value=MagicMock(expected_move_weekly=5.0),
        ),
        patch(
            "market_analysis.sentiment.max_pain._calculate_max_pain_raw",
            new_callable=AsyncMock,
            return_value={
                "symbol": "AAPL",
                "expiry": EXPIRY,
                "calculation_mode": "OI",
                "is_degraded": 0,
                "circuit_breaker_triggered": 0,
                **mp_res,
            },
        ),
        patch(
            "market_analysis.sentiment.max_pain.IVContext.get_expected_move",
            new_callable=AsyncMock,
            return_value={"expected_move_lower": 1.0, "expected_move_upper": 2.0},
        ),
        patch("database.save_market_cache", save),
    ):
        result = await get_unified_max_pain("AAPL", force_refresh=True)
    return result, save


async def test_breaker_positive_deviation_keeps_none_and_zero_cache() -> None:
    result, save = await _unified(170.5, {"max_pain": 105.0})
    assert result["max_pain"] is None
    assert result["circuit_breaker_triggered"] is True
    assert result["breaker_deviation_pct"] == pytest.approx(38.4)
    # 寫入 market_cache 的痛點必須仍是 0.0（watchlist 直接讀這欄、不看旗標）
    assert _saved_mp(save) == 0.0


async def test_breaker_negative_deviation_uses_spot_as_denominator() -> None:
    result, save = await _unified(156.67, {"max_pain": 580.0})
    assert result["max_pain"] is None
    assert result["breaker_deviation_pct"] == pytest.approx(-270.2)
    assert _saved_mp(save) == 0.0


async def test_breaker_prefers_raw_deviation_from_raw_result() -> None:
    result, _ = await _unified(
        100.0, {"max_pain": 0.0, "raw_deviation_pct": -85.0, "is_stale": True}
    )
    assert result["circuit_breaker_triggered"] is True
    assert result["breaker_deviation_pct"] == -85.0


async def test_breaker_placeholder_zero_has_no_deviation() -> None:
    result, save = await _unified(100.0, {"max_pain": 0.0})
    assert result["circuit_breaker_triggered"] is True
    assert result["breaker_deviation_pct"] is None
    assert _saved_mp(save) == 0.0


async def test_non_breaker_has_no_deviation() -> None:
    result, _ = await _unified(100.0, {"max_pain": 101.0, "raw_deviation_pct": 5.0})
    assert result["circuit_breaker_triggered"] is False
    assert result["max_pain"] == 101.0
    assert result["breaker_deviation_pct"] is None


@pytest.mark.parametrize(
    "spot,strike",
    [
        (0.0, 100.0),
        (100.0, 0.0),
        (100.0, -1.0),
        (float("nan"), 100.0),
        (100.0, float("inf")),
        (True, 100.0),
        (100.0, None),
    ],
)
def test_raw_deviation_pct_rejects_invalid(spot: Any, strike: Any) -> None:
    assert _raw_deviation_pct(spot, strike) is None


# ── _calculate_max_pain_raw 30% 分支 ───────────────────────────────────
def _chain() -> Any:
    df = pd.DataFrame(
        {"strike": [100.0, 110.0], "openInterest": [500.0, 500.0], "volume": [1, 1]}
    )
    return SimpleNamespace(
        calls=df.copy(), puts=df.copy(), underlying=100.0, snapshot_ts=None
    )


async def _raw(
    old_cache: Optional[dict[str, Any]], kv: Any = None, mc: Any = None
) -> dict[str, Any]:
    expiry = (date.today() + timedelta(days=3)).strftime("%Y-%m-%d")
    with (
        patch(
            "services.market_data_service.get_quote",
            new_callable=AsyncMock,
            return_value={"c": 100.0},
        ),
        patch(
            "services.market_data_service.get_option_chain",
            new_callable=AsyncMock,
            return_value=_chain(),
        ),
        patch(
            "services.market_data_service.get_stock_splits",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "services.market_data_service.check_and_reconcile_max_pain_anomaly",
            new_callable=AsyncMock,
        ),
        patch("database.cache.get_kv_cache", kv or (lambda _k: None)),
        patch("database.get_market_cache", mc or (lambda *_a, **_k: old_cache)),
        patch.object(mp_mod, "_calculate_max_pain_with_weights", return_value=150.0),
    ):
        return await _calculate_max_pain_raw("AAPL", expiry)


async def test_raw_swr_branch_carries_raw_deviation() -> None:
    res = await _raw({"max_pain": 0.0, "circuit_breaker_triggered": 1})
    assert res["is_stale"] is True
    assert res["raw_deviation_pct"] == -50.0


async def test_raw_no_cache_branch_carries_raw_deviation() -> None:
    res = await _raw(None)
    assert res["circuit_breaker_triggered"] == 0
    assert res["raw_deviation_pct"] == -50.0


async def test_kv_and_market_cache_reads_off_event_loop() -> None:
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    def _kv(_key: str) -> None:
        seen["kv"] = threading.get_ident()

    def _mc(*_a: Any, **_k: Any) -> None:
        seen["mc"] = threading.get_ident()

    await _raw(None, kv=_kv, mc=_mc)
    assert seen["kv"] != loop_thread
    assert seen["mc"] != loop_thread


# ── symbol_deep_dive 欄位 ──────────────────────────────────────────────
def test_deep_dive_source_exposes_breaker_keys() -> None:
    import inspect

    from cogs.unified_terminal import symbol_deep_dive as sdd

    src = inspect.getsource(sdd)
    assert 'result["max_pain_breaker"]' in src
    assert 'result["max_pain_breaker_pct"]' in src


# ── /x 通道 4 ──────────────────────────────────────────────────────────
def _reasons(**over: Any) -> str:
    route = _build(call_wall=170.0, **over)
    assert route is not None
    verdict = evaluate_track_gate(
        _gate_input(route.gate, matrix=None, squeeze_stop_pct=None)
    )
    return "｜".join(verdict.reasons)


def test_ch4_breaker_reason_with_pct() -> None:
    text = _reasons(max_pain=0.0, max_pain_breaker=True, max_pain_breaker_pct=-270.2)
    assert HOT in text and "斷路器" in text and "-270.2%" in text
    assert "缺失" not in text


def test_ch4_breaker_reason_without_pct() -> None:
    text = _reasons(max_pain=0.0, max_pain_breaker=True, max_pain_breaker_pct=None)
    assert HOT in text and "超出 ±30% 斷路器" in text and "缺失" not in text


def test_ch4_breaker_nan_pct_treated_as_unknown() -> None:
    text = _reasons(
        max_pain=0.0, max_pain_breaker=True, max_pain_breaker_pct=float("nan")
    )
    assert "nan" not in text and HOT in text


def test_ch4_plain_missing_keeps_original_text() -> None:
    assert "資料否決：Max Pain 缺失" in _reasons(max_pain=0.0)


def test_ch4_degraded_outranks_breaker() -> None:
    text = _reasons(max_pain=0.0, max_pain_degraded=True, max_pain_breaker=True)
    assert "資料否決：Max Pain 資料降級" in text and HOT not in text


@pytest.mark.parametrize("extreme", [False, True])
def test_breaker_reason_worst_case_within_cap(extreme: bool) -> None:
    data = _worst_case_data(extreme)
    data.update(
        macro_state=replace(MACRO_B, stale_age_seconds=300.0),
        macro_mdd_known=True,
        sto_cap_records_ok=True,
        sto_cap_records=(replace(_cap(286.0), expiry="2026-10-30"),),
        pin_noise=_pin(
            as_of_et_date=date(2026, 10, 6),
            call_wall=285.0,
            ex_weekly_call_wall=300.0,
        ),
        session_vwap=284.0,
        session_vwap_date=date(2026, 10, 7),
        max_pain=0.0,
        max_pain_breaker=True,
        max_pain_breaker_pct=-270.2,
        entry_max_pain=0.0,
        entry_max_pain_breaker=True,
        entry_max_pain_breaker_pct=-270.2,
    )
    embed = _render_embed(data, datetime(2026, 10, 7, 12, 0, tzinfo=ny_tz))
    assert data["x_channel_route"] is not None
    text = "\n".join(f.value or "" for f in embed.fields) + (embed.description or "")
    assert HOT in text
    total = len(embed.title or "") + len(embed.description or "")
    total += len(embed.footer.text or "")
    total += sum(len(f.name or "") + len(f.value or "") for f in embed.fields)
    assert total <= _MAX_TOTAL_LEN, total


# ── 雷達 ───────────────────────────────────────────────────────────────
def _cell(cb: bool, fixed_income: bool = False) -> str:
    return _format_event_max_pain_cell(
        {"earnings_tte_hours": None, "dte_er": None},
        100.0,
        0.0,
        {},
        [],
        cb,
        fixed_income,
    )


def test_radar_breaker_cell_is_not_dashes() -> None:
    assert _cell(True).endswith("MP:過熱")
    assert "MP:--" not in _cell(True)


def test_radar_plain_missing_and_fixed_income_stay_dashes() -> None:
    assert _cell(False).endswith("MP:--")
    assert _cell(True, fixed_income=True).endswith("MP:--")


# ── /max_pain ──────────────────────────────────────────────────────────
def _embed_text(embed: Any) -> str:
    return "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)


def test_max_pain_embed_breaker_shows_pct() -> None:
    text = _embed_text(
        create_max_pain_embed(
            "AAA",
            {
                "circuit_breaker_triggered": True,
                "max_pain": None,
                "breaker_deviation_pct": -270.2,
                "expiry": EXPIRY,
            },
        )
    )
    assert "-270.2%" in text and "已觸發自動斷路" in text and HOT in text


def test_max_pain_embed_breaker_without_pct() -> None:
    text = _embed_text(
        create_max_pain_embed(
            "AAA", {"circuit_breaker_triggered": True, "expiry": EXPIRY}
        )
    )
    assert HOT in text and "超出 ±30%" in text and "已觸發自動斷路" in text


def test_max_pain_embed_missing_without_flag_is_not_breaker() -> None:
    embed = create_max_pain_embed("AAA", {"max_pain": None, "expiry": EXPIRY})
    text = _embed_text(embed)
    assert "缺少痛點" in text
    assert "斷路" not in text and HOT not in text
    assert "執行建議" not in text


# ── /skew_scan ─────────────────────────────────────────────────────────
def _scan_text(mp_data: dict[str, Any]) -> str:
    embed = create_sentiment_scan_embed("NVDA", {}, {}, [], mp_data)
    return "\n".join(
        [embed.title or "", embed.description or ""]
        + [f"{f.name}\n{f.value}" for f in embed.fields]
    )


def test_skew_scan_breaker_text() -> None:
    text = _scan_text(
        {
            "max_pain": None,
            "circuit_breaker_triggered": True,
            "breaker_deviation_pct": -270.2,
            "is_converging": False,
        }
    )
    assert HOT in text and "-270.2%" in text
    assert "$None" not in text
    assert "尚有距離" not in text
    assert "數據源缺失" not in text


def test_skew_scan_plain_missing_stays_source_missing() -> None:
    text = _scan_text({"max_pain": None, "is_converging": False})
    assert "數據源缺失" in text


# ── push_engine_ch1_inputs ─────────────────────────────────────────────
async def test_ch1_inputs_breaker_gap(env: _Env) -> None:  # noqa: F811
    env.max_pain.return_value = {
        "max_pain": None,
        "circuit_breaker_triggered": True,
        "is_degraded": False,
        "is_stale": False,
    }
    snap = await _load()
    joined = "｜".join(snap.data_gaps)
    assert HOT in joined
    assert "Max Pain 缺失" not in joined
    assert snap.max_pain is None


async def test_ch1_inputs_plain_missing_keeps_original(env: _Env) -> None:  # noqa: F811
    env.max_pain.return_value = {
        "max_pain": None,
        "is_degraded": False,
        "is_stale": False,
    }
    snap = await _load()
    assert "Max Pain 缺失" in snap.data_gaps


def test_max_pain_embed_breaker_nan_pct() -> None:
    text = _embed_text(
        create_max_pain_embed(
            "AAA",
            {
                "circuit_breaker_triggered": True,
                "max_pain": None,
                "breaker_deviation_pct": float("nan"),
                "expiry": EXPIRY,
            },
        )
    )
    assert HOT in text and "超出 ±30%" in text
    assert "nan" not in text.lower()


def test_skew_scan_breaker_nan_pct() -> None:
    text = _scan_text(
        {
            "max_pain": None,
            "circuit_breaker_triggered": True,
            "breaker_deviation_pct": float("nan"),
            "is_converging": False,
        }
    )
    assert HOT in text
    assert "nan%" not in text.lower() and "$None" not in text
