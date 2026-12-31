"""賣 Put 禁令（#387）套用於 `/scan` 與 `/x` 的「賣 Put (16Δ)」列。"""

from datetime import date, timedelta
from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pytest

from cogs.embed_builder import create_scan_embed
from database.user_settings import USER_CONTEXT_LOAD_FAILED_WARNING
from market_analysis.sell_put_guard import evaluate_sell_put_block
from models.quant import IVMetrics
from tests.unit.test_embed_layout_batch_a import _full_scan_data
from tests.unit.test_user_context_load_failed import _run_manual_scan
from tests.unit.test_x_panel_embed_budget import _mrvl_data
from tests.unit.test_x_panel_gex_uoa_coherence import _NOW, _render

_GEX = {"net_gex": 5.0e6, "put_wall": 90.0, "gex_profile": {}, "spot": 100.0}


@pytest.fixture(autouse=True)
def _no_calendar_db() -> Iterator[None]:
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        yield


def _block(**over: Any) -> list[str]:
    kw: dict[str, Any] = dict(
        gex=dict(_GEX), spot=100.0, ivr=50.0, earnings_within_window=False
    )
    kw.update(over)
    return evaluate_sell_put_block(**kw)


# ---------------------------------------------------------------- 純函式
def test_allowed_and_ivr_boundary() -> None:
    assert _block() == []
    assert _block(ivr=80.0) == []
    assert _block(ivr=80.01) == ["IVR>80"]


@pytest.mark.parametrize("ivr", [None, float("nan"), float("inf"), True, -1.0])
def test_ivr_unknown(ivr: Any) -> None:
    assert _block(ivr=ivr) == ["IVR未知"]


@pytest.mark.parametrize(
    "over",
    [{"net_gex": -1.0}, {"put_wall": 101.0}, {"gamma_flip": 101.0}],
    ids=["net_gex", "below_put_wall", "below_flip"],
)
def test_negative_gamma(over: dict[str, Any]) -> None:
    assert _block(gex={**_GEX, **over}) == ["負Gamma"]


def test_negative_gamma_from_profile_flip() -> None:
    gex = {**_GEX, "gex_profile": {"100.0": -5.0, "105.0": 5.0}}
    assert _block(gex=gex) == ["負Gamma"]


def test_missing_vs_zero_net_gex() -> None:
    assert _block(gex={**_GEX, "net_gex": 0.0}) == []
    for bad in (None, float("nan"), False, "x"):
        assert _block(gex={**_GEX, "net_gex": bad}) == ["GEX未知"]
    assert _block(gex=None) == ["GEX未知"]
    assert _block(gex={**_GEX, "put_wall": 0.0}) == ["GEX未知"]


def test_stale_cache_is_unknown_rth_lock_is_not() -> None:
    assert _block(gex={**_GEX, "_is_stale_cache": True}) == ["GEX未知"]
    stale_neg = {**_GEX, "_is_stale_cache": True, "net_gex": -1.0}
    assert _block(gex=stale_neg) == ["負Gamma", "GEX未知"]
    assert _block(gex={**_GEX, "_rth_locked": True, "_is_stale_cache": False}) == []
    assert _block(gex={**_GEX, "_rth_locked": True}) == []


def test_earnings() -> None:
    assert _block(earnings_within_window=True) == ["財報14日內"]


# ---------------------------------------------------------------- /x
def _x_data(**over: Any) -> dict[str, Any]:
    d = _mrvl_data()
    d["iv_rank"] = 50.0
    d["iv_data"].has_earnings_event = False
    d.update(over)
    return d


def _row(data: dict[str, Any]) -> str:
    text, _ = _render(data)
    return next(ln for ln in text.splitlines() if "賣 Put (16Δ)" in ln)


def test_x_allowed_keeps_contract_line() -> None:
    assert "禁賣" not in _row(_x_data())
    assert "禁賣" not in _row(_x_data(iv_rank=80.0))


@pytest.mark.parametrize(
    "key,value,reason",
    [
        ("net_gex", -1.0, "負Gamma"),
        ("net_gex", None, "GEX未知"),
        ("put_wall", 300.0, "負Gamma"),
    ],
)
def test_x_gex_blocks(key: str, value: Any, reason: str) -> None:
    d = _x_data()
    d["gex_profile_data"][key] = value
    row = _row(d)
    assert f"⛔ 禁賣 Put（{reason}" in row and "口" not in row


@pytest.mark.parametrize("ivr,reason", [(None, "IVR未知"), (80.01, "IVR>80")])
def test_x_ivr_blocks(ivr: Any, reason: str) -> None:
    row = _row(_x_data(iv_rank=ivr))
    assert reason in row and "口" not in row


def test_x_earnings_and_fetch_failure_block() -> None:
    d = _x_data()
    d["iv_data"].has_earnings_event = True
    assert "財報14日內" in _row(d)
    assert "GEX未知" in _row(_x_data(gex_profile_data=None))
    assert "GEX未知" in _row(_x_data(gex_profile_data=None, kelly_sizing=None))


def test_x_stale_gex_blocks_rth_lock_allows() -> None:
    d = _x_data()
    d["gex_profile_data"]["_is_stale_cache"] = True
    assert "GEX未知" in _row(d)
    d = _x_data()
    d["gex_profile_data"].update(_rth_locked=True, _is_stale_cache=False)
    assert "禁賣" not in _row(d)


@pytest.mark.parametrize("days,blocked", [(0, True), (14, True), (15, False)])
def test_x_calendar_cache_earnings(days: int, blocked: bool) -> None:
    cached = {"earnings_date": (_NOW.date() + timedelta(days=days)).isoformat()}
    with patch("database.calendar_cache.get_cached_earnings", return_value=cached):
        assert ("財報14日內" in _row(_x_data())) is blocked


# ---------------------------------------------------------------- /scan
async def _scan(
    *,
    gex: Any = None,
    iv_rank: Any = 50.0,
    earnings: bool = False,
    gex_error: bool = False,
    iv_error: bool = False,
    strategy: str = "STO_PUT",
    iv_source: Any = "LIVE_IV",
    phase: str = "盤後",
    failed: bool = False,
    spy_missing: bool = False,
    extra: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], AsyncMock]:
    iv = IVMetrics(
        symbol="AAA",
        iv_rank=iv_rank,
        iv_source=iv_source,
        has_earnings_event=earnings,
    )
    iv_mock = AsyncMock(return_value=iv)
    if iv_error:
        iv_mock.side_effect = RuntimeError("boom")
    gex_mock = AsyncMock(return_value=dict(_GEX) if gex is None else gex)
    if gex_error:
        gex_mock.side_effect = RuntimeError("boom")
    with (
        patch(
            "market_analysis.sentiment_engine.SentimentEngine."
            "fetch_and_calculate_iv_metrics",
            new=iv_mock,
        ),
        patch(
            "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
            new=gex_mock,
        ),
        patch(
            "cogs.embed_builders.portfolio_embeds._session_phase",
            return_value=phase,
        ),
    ):
        _, data = await _run_manual_scan(
            failed, strategy=strategy, spy_missing=spy_missing, extra=extra
        )
    return data, gex_mock


@pytest.mark.asyncio
async def test_scan_allowed() -> None:
    data, _ = await _scan(iv_rank=80.0)
    assert "sell_put_block_reasons" not in data
    assert data["safe_qty"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"gex": {**_GEX, "net_gex": -1.0}}, "負Gamma"),
        ({"gex": {"put_wall": 90.0}}, "GEX未知"),
        ({"gex_error": True}, "GEX未知"),
        ({"iv_rank": None}, "IVR未知"),
        ({"iv_rank": 80.01}, "IVR>80"),
        ({"iv_error": True}, "IVR未知"),
        ({"earnings": True}, "財報14日內"),
        ({"gex": {**_GEX, "_is_stale_cache": True}}, "GEX未知"),
        ({"iv_source": "UNAVAILABLE"}, "IVR未知"),
        ({"iv_source": "HV_PROXY"}, "IVR未知"),
        ({"iv_source": "STORED_IV", "phase": "盤中"}, "IVR未知"),
    ],
)
async def test_scan_blocks(kwargs: dict[str, Any], reason: str) -> None:
    data, _ = await _scan(**kwargs)
    assert reason in data["sell_put_block_reasons"]
    assert data["safe_qty"] == 0 and data["hedge_spy"] == 0.0
    # 0 口：曝險僅剩既有部位 20 股 × $500 / $50,000
    assert data["projected_exposure_pct"] == 20.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"iv_source": "STORED_IV", "phase": "盤後"},
        {"gex": {**_GEX, "_rth_locked": True, "_is_stale_cache": False}},
    ],
)
async def test_scan_off_session_snapshots_allowed(kwargs: dict[str, Any]) -> None:
    data, _ = await _scan(**kwargs)
    assert "sell_put_block_reasons" not in data


@pytest.mark.asyncio
@pytest.mark.parametrize("days,blocked", [(0, True), (14, True), (15, False)])
async def test_scan_earnings_days(days: int, blocked: bool) -> None:
    data, _ = await _scan(extra={"earnings_days": days})
    assert ("sell_put_block_reasons" in data) is blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("days,blocked", [(14, True), (15, False)])
async def test_scan_calendar_cache_earnings(days: int, blocked: bool) -> None:
    cached = {"earnings_date": (date.today() + timedelta(days=days)).isoformat()}
    with patch("database.calendar_cache.get_cached_earnings", return_value=cached):
        data, _ = await _scan()
    assert ("sell_put_block_reasons" in data) is blocked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failed,spy_missing", [(False, True), (True, False), (True, True)]
)
async def test_scan_blocked_unknown_exposure(failed: bool, spy_missing: bool) -> None:
    data, _ = await _scan(iv_rank=None, failed=failed, spy_missing=spy_missing)
    assert data["projected_exposure_pct"] is None
    warnings = data["nro_warnings"]
    assert (USER_CONTEXT_LOAD_FAILED_WARNING in warnings) is failed
    assert any("SPY 現價資料不足" in w for w in warnings) is spy_missing
    text = _card(
        sell_put_block_reasons=data["sell_put_block_reasons"],
        projected_exposure_pct=None,
        nro_warnings=warnings,
    )
    for w in warnings:
        assert w in text
    assert "成交後" not in text and "風險受控" not in text and "0.0%" not in text


def test_scan_card_blocked_exposure_wording() -> None:
    text = _card(sell_put_block_reasons=["IVR未知"])
    assert "現有部位曝險: +5.0%" in text and "成交後" not in text


@pytest.mark.asyncio
async def test_scan_other_strategy_unchanged() -> None:
    data, gex_mock = await _scan(strategy="BTO_CALL", gex_error=True)
    assert gex_mock.await_count == 0
    assert "sell_put_block_reasons" not in data
    assert data["safe_qty"] == 3


# ---------------------------------------------------------------- /scan 卡片
def _card(**over: Any) -> str:
    data = _full_scan_data()
    data.update(
        strategy="STO_PUT",
        ai_decision="APPROVE",
        safe_qty=0,
        hedge_spy=0.0,
        projected_exposure_pct=5.0,
    )
    data.update(over)
    embed = create_scan_embed(data)
    parts = [embed.title or "", embed.description or ""]
    parts += [f"{f.name}\n{f.value}" for f in embed.fields]
    return "\n".join(parts)


def test_scan_card_blocked_has_no_put_advice() -> None:
    text = _card(sell_put_block_reasons=["負Gamma", "IVR未知"])
    assert "⛔ 禁賣 Put，觀望（負Gamma｜IVR未知）" in text
    for banned in (
        "賣出賣權",
        "履約價",
        "凱利",
        "適宜收租",
        "損益兩平",
        "中價掛單",
        "原始建議",
        "APPROVE",
    ):
        assert banned not in text, banned


def test_scan_card_allowed_unchanged() -> None:
    text = _card()
    assert "賣出賣權" in text and "中價掛單" in text and "APPROVE" in text
