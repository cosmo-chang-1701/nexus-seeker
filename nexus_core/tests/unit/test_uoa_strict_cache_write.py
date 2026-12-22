"""UOA 抓取失敗不得以空清單覆寫任何快取；抓取成功但沒有異常活動仍照常覆寫。"""

import logging
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from cogs.unified_terminal.radar_data import RadarDataMixin
from market_analysis.intraday_pipeline import IntradayScanPipeline
from market_analysis.sentiment import uoa_detector
from market_analysis.sentiment.uoa_detector import (
    UoaFetchError,
    detect_uoa,
    detect_uoa_with_physical_caps,
    last_chain_oi_missing,
)

_EXPIRIES = ["2026-08-28", "2026-09-04"]
_CAPS_DETECT = (
    "market_analysis.sentiment_engine.SentimentEngine.detect_uoa_with_physical_caps"
)
_FAILURES = ["no_expiries", "spot_raises", "spot_zero", "chain_raises", "chain_none"]
_DETECTOR_LOGGER = "market_analysis.sentiment.uoa_detector"
# 非 strict 各失敗情境原本的偵測器 log 等級（無到期日、期權鏈回 None 本就不記錄）。
_LENIENT_LOG_LEVELS: dict[str, list[int]] = {
    "no_expiries": [],
    "spot_raises": [logging.WARNING, logging.ERROR],
    "spot_zero": [logging.ERROR],
    "chain_raises": [logging.ERROR],
    "chain_none": [],
}


class _Chain:
    def __init__(self) -> None:
        self.calls = pd.DataFrame([])
        self.puts = pd.DataFrame([])


def _market_data_patches(case: str) -> tuple[Any, Any, Any]:
    expiries: list[str] = [] if case == "no_expiries" else _EXPIRIES
    quote = AsyncMock(return_value={"c": 0.0 if case == "spot_zero" else 100.0})
    if case == "spot_raises":
        quote = AsyncMock(side_effect=RuntimeError("quote down"))

    async def _chain(symbol: str, expiry: str, **_: Any) -> Optional[_Chain]:
        # 只讓第二個到期日失敗，驗證「任一失敗即整體失敗」。
        if expiry == _EXPIRIES[1]:
            if case == "chain_raises":
                raise RuntimeError("chain down")
            if case == "chain_none":
                return None
        return _Chain()

    return (
        patch(
            "services.market_data_service.get_all_option_expiries",
            AsyncMock(return_value=expiries),
        ),
        patch("services.market_data_service.get_quote", quote),
        patch("services.market_data_service.get_option_chain", _chain),
    )


@pytest.mark.parametrize("case", _FAILURES)
async def test_strict_raises_on_fetch_failure(case: str) -> None:
    p_exp, p_quote, p_chain = _market_data_patches(case)
    with p_exp, p_quote, p_chain:
        for detect in (detect_uoa, detect_uoa_with_physical_caps):
            uoa_detector._chain_oi_missing_cache["FAIL"] = True
            with pytest.raises(UoaFetchError):
                await detect("FAIL", strict=True)
            assert last_chain_oi_missing("FAIL") is None


@pytest.mark.parametrize("case", _FAILURES)
async def test_lenient_default_returns_empty_on_fetch_failure(case: str) -> None:
    p_exp, p_quote, p_chain = _market_data_patches(case)
    with p_exp, p_quote, p_chain:
        assert await detect_uoa("FAIL") == []
        assert await detect_uoa_with_physical_caps("FAIL") == ([], [])


def _detector_levels(caplog: pytest.LogCaptureFixture) -> list[int]:
    return [
        r.levelno
        for r in caplog.records
        if r.name == _DETECTOR_LOGGER and r.levelno >= logging.WARNING
    ]


@pytest.mark.parametrize("case", _FAILURES)
async def test_strict_fetch_failure_not_logged_by_detector(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=_DETECTOR_LOGGER)
    p_exp, p_quote, p_chain = _market_data_patches(case)
    with p_exp, p_quote, p_chain:
        for detect in (detect_uoa, detect_uoa_with_physical_caps):
            with pytest.raises(UoaFetchError):
                await detect("FAIL", strict=True)
    assert _detector_levels(caplog) == []


@pytest.mark.parametrize("case", _FAILURES)
async def test_non_strict_fetch_failure_still_logged(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=_DETECTOR_LOGGER)
    p_exp, p_quote, p_chain = _market_data_patches(case)
    with p_exp, p_quote, p_chain:
        assert await detect_uoa("FAIL", strict=False) == []
        assert _detector_levels(caplog) == _LENIENT_LOG_LEVELS[case]
        caplog.clear()
        assert await detect_uoa_with_physical_caps("FAIL", strict=False) == ([], [])
        assert _detector_levels(caplog) == _LENIENT_LOG_LEVELS[case]


async def test_strict_wraps_unexpected_detection_error() -> None:
    with patch.object(
        uoa_detector,
        "_fetch_and_combine_chains",
        AsyncMock(side_effect=ValueError("boom")),
    ):
        for detect in (detect_uoa, detect_uoa_with_physical_caps):
            with pytest.raises(UoaFetchError) as exc_info:
                await detect("FAIL", strict=True)
            assert isinstance(exc_info.value.__cause__, ValueError)


async def test_strict_with_empty_chains_returns_empty() -> None:
    p_exp, p_quote, p_chain = _market_data_patches("ok")
    with p_exp, p_quote, p_chain:
        assert await detect_uoa("EMPTY", strict=True) == []
        assert await detect_uoa_with_physical_caps("EMPTY", strict=True) == ([], [])


async def _refresh(detect: AsyncMock) -> tuple[AsyncMock, AsyncMock]:
    pipeline = IntradayScanPipeline(MagicMock())
    save_kv = AsyncMock()
    save_history = AsyncMock()
    with patch(
        "market_analysis.sentiment_engine.SentimentEngine.detect_uoa", detect
    ), patch("database.cache.save_kv_cache", save_kv), patch(
        "database.uoa_history.save_uoa_observations", save_history
    ), patch(
        "market_analysis.evaluation_recorder.current_bar_ts", return_value="bar-ts"
    ):
        await pipeline._refresh_uoa_cache("MU")
    return save_kv, save_history


async def test_pipeline_fetch_error_writes_nothing() -> None:
    save_kv, save_history = await _refresh(AsyncMock(side_effect=UoaFetchError("down")))

    save_kv.assert_not_awaited()
    save_history.assert_not_awaited()


async def test_pipeline_empty_result_overwrites() -> None:
    save_kv, save_history = await _refresh(AsyncMock(return_value=[]))

    save_kv.assert_awaited_once_with("uoa_MU", [])
    save_history.assert_awaited_once_with("MU", "bar-ts", [])


async def _run_slow_path(
    detect: AsyncMock,
    uoa_snapshot: tuple[Any, Optional[float]] = (None, 0.0),
) -> tuple[dict[str, Any], dict[str, Any]]:
    df_hist = pd.DataFrame(
        {
            "Open": [100.0] * 25,
            "High": [102.0] * 25,
            "Low": [98.0] * 25,
            "Close": [100.0] * 25,
            "Volume": [1000] * 25,
        }
    )
    saved: dict[str, Any] = {}

    async def _save_kv(key: str, val: Any) -> None:
        saved[key] = val

    returns: dict[str, Any] = {
        "services.market_data_service.get_quote": {"c": 124.0},
        "services.market_data_service.get_all_option_expiries": [],
        "services.market_data_service.get_history_df": df_hist,
        "market_analysis.sentiment_engine.SentimentEngine.calculate_skew": None,
        "market_analysis.sentiment_engine.SentimentEngine.fetch_and_calculate_iv_metrics": None,
        "market_analysis.sentiment_engine.SentimentEngine.get_unified_max_pain": {
            "max_pain": 120.0,
            "is_stale": False,
        },
        "market_analysis.sentiment_engine.SentimentEngine.calculate_pcr": {
            "volume_pcr": 0.8,
            "oi_pcr": 0.9,
        },
        "market_analysis.sentiment_engine.SentimentEngine.get_expected_move": {},
        "market_analysis.index_microstructure.fetch_symbol_gex_metrics": {
            "put_wall": 110.0,
            "call_wall": 130.0,
            "net_gex": 100.0,
            "gex_profile": {},
        },
        "market_analysis.atr_utils.fetch_atr_15m": 1.5,
    }

    def _kv_with_age(key: str) -> tuple[Any, Optional[float]]:
        return uoa_snapshot if key == "uoa_NVDA" else (None, 0.0)

    patchers: list[Any] = [
        patch(target, new_callable=AsyncMock, return_value=value)
        for target, value in returns.items()
    ]
    patchers += [
        patch(_CAPS_DETECT, detect),
        patch(
            "database.squeeze_cache.get_squeeze_cache",
            return_value={"is_expired": False, "is_squeezing": False, "momentum": 0.0},
        ),
        patch("database.cache.save_kv_cache", side_effect=_save_kv),
        patch("database.cache.get_kv_cache_with_age", side_effect=_kv_with_age),
    ]
    for patcher in patchers:
        patcher.start()
    try:
        result = await RadarDataMixin()._fetch_sym_radar_data_slow_raw("NVDA")
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
    detect.assert_awaited_once_with("NVDA", strict=True)
    return result, saved


async def test_slow_path_fetch_error_skips_uoa_caches() -> None:
    result, saved = await _run_slow_path(AsyncMock(side_effect=UoaFetchError("down")))

    assert result["uoa"] == []
    assert "uoa_NVDA" not in saved
    assert "uoa" not in saved["radar_terminal_NVDA"]


@pytest.mark.parametrize("age", [600.0, 1800.0, 1800.1, 4000.0])
async def test_slow_path_fetch_error_falls_back_to_cached_uoa(age: float) -> None:
    snapshot = [{"strike": 130.0, "notional_value": 1.0}]
    result, saved = await _run_slow_path(
        AsyncMock(side_effect=UoaFetchError("down")), (snapshot, age)
    )

    # 超過 1800 秒的成交不交給決策端，但年齡仍如實回報供面板標示過期。
    assert result["uoa"] == (snapshot if age <= 1800.0 else [])
    assert result["uoa_age_seconds"] == age
    assert result["_freshness"]["uoa_age_seconds"] == age
    assert "uoa_NVDA" not in saved
    assert "uoa" not in saved["radar_terminal_NVDA"]


async def test_slow_path_fetch_error_without_cache_has_unknown_age() -> None:
    result, saved = await _run_slow_path(
        AsyncMock(side_effect=UoaFetchError("down")), (None, None)
    )

    assert result["uoa"] == []
    assert result["uoa_age_seconds"] is None
    assert result["_freshness"]["uoa_age_seconds"] is None
    assert "uoa_NVDA" not in saved


@pytest.mark.parametrize("uoa", [[], [{"strike": 130.0, "notional_value": 1.0}]])
async def test_slow_path_success_writes_uoa_caches(uoa: list[Any]) -> None:
    result, saved = await _run_slow_path(AsyncMock(return_value=(uoa, [])))

    assert result["uoa"] == uoa
    assert saved["uoa_NVDA"] == uoa
    assert saved["radar_terminal_NVDA"]["uoa"] == uoa
