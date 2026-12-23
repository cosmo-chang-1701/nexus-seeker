"""Yahoo 確認無期權的訊號，以及雷達對這類標的的 GEX／UOA 缺失豁免。"""

import asyncio
import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from cogs.embed_builders._radar_freshness import assess_radar_row
from cogs.embed_builders.market_embeds import build_radar_scan_embed
from market_analysis.index_microstructure import _empty_gex_fallback
from services import market_data_service as mds
from services.market_data_service import options
from tests.unit.test_radar_fast_path_freshness import (
    _drain_loop,
    _rows,
    _rth_patches,
    _run_fast,
    _run_slow,
)

_OPT = "services.market_data_service.options."
_UOA_DETECT = "market_analysis.sentiment_engine.SentimentEngine.detect_uoa"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("cogs.unified_terminal.radar_data._active_swr_tasks", set())
    monkeypatch.setattr(
        "cogs.unified_terminal.radar_data._gex_revalidate_last_attempt", {}
    )
    mds.clear_options_cache()
    yield
    mds.clear_options_cache()


def _confirm(symbol: str = "NVDA") -> None:
    mds._no_options_confirmed_cache[symbol] = time.time() + 3600


def _ticker(expiries: tuple[str, ...] = (), underlying: Any = None) -> MagicMock:
    ticker = MagicMock()
    ticker.options = expiries
    ticker._underlying = underlying
    return ticker


async def _fetch(
    edge_body: Optional[dict[str, Any]] = None,
    edge_error: Optional[Exception] = None,
    ticker: Optional[MagicMock] = None,
    call_error: Optional[Exception] = None,
    rate_limited: bool = False,
    symbol: str = "NVDA",
) -> tuple[list[str], MagicMock]:
    """執行一次到期日抓取；edge_body 與 edge_error 皆為 None 代表未設定 edge。"""
    with ExitStack() as st:
        use_edge = edge_body is not None or edge_error is not None
        st.enter_context(
            patch("config.TUNNEL_URL", "http://edge.test" if use_edge else "")
        )
        response = MagicMock()
        response.data = edge_body
        response.response.status_code = 200
        st.enter_context(patch(_OPT + "get_edge_client"))
        st.enter_context(
            patch(
                _OPT + "_edge_get_counted",
                new=AsyncMock(return_value=response, side_effect=edge_error),
            )
        )
        st.enter_context(patch(_OPT + "asyncio.sleep", new=AsyncMock()))
        st.enter_context(
            patch(_OPT + "is_yahoo_rate_limited", return_value=rate_limited)
        )

        async def _call_yf(fn: Any, *a: Any, **kw: Any) -> Any:
            if call_error is not None:
                raise call_error
            return fn()

        st.enter_context(patch(_OPT + "call_yf", new=_call_yf))
        ticker_cls = st.enter_context(
            patch(_OPT + "yf.Ticker", return_value=ticker or _ticker())
        )
        result = await mds.get_all_option_expiries(symbol)
    return result, ticker_cls


_MARKED: dict[str, Any] = {"status": "success", "data": [], "no_options": True}


@pytest.mark.asyncio
async def test_edge_marker_confirms_and_skips_direct_call() -> None:
    result, ticker_cls = await _fetch(edge_body=_MARKED)
    assert result == []
    assert mds.is_confirmed_no_options("nvda") is True
    ticker_cls.assert_not_called()
    # 空清單不得寫入到期日快取
    assert "NVDA" not in mds._option_expiries_cache


@pytest.mark.asyncio
async def test_edge_empty_without_marker_is_unknown() -> None:
    result, ticker_cls = await _fetch(edge_body={"status": "success", "data": []})
    assert result == []
    ticker_cls.assert_called_once()
    assert mds.is_confirmed_no_options("NVDA") is False


@pytest.mark.parametrize(
    ("underlying", "expected"),
    [({"symbol": "NVDA"}, True), ({}, False), (None, False), (MagicMock(), False)],
)
@pytest.mark.asyncio
async def test_direct_empty_confirms_only_with_yahoo_quote(
    underlying: Any, expected: bool
) -> None:
    result, _ = await _fetch(ticker=_ticker(underlying=underlying))
    assert result == []
    assert mds.is_confirmed_no_options("NVDA") is expected


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"edge_error": mds.YahooRateLimitedError("429")}, id="rate_limit"),
        pytest.param({"edge_error": mds.YahooEdgeBusyError("503")}, id="busy_503"),
        pytest.param(
            {"edge_error": mds.YahooEdgeBusyError(str(httpx.ReadTimeout("t")))},
            id="timeout",
        ),
        pytest.param(
            {"edge_error": RuntimeError("edge"), "call_error": RuntimeError("yf")},
            id="edge_and_direct_fail",
        ),
        pytest.param({"rate_limited": True}, id="cooldown"),
        pytest.param(
            {
                "edge_body": {"status": "error", "data": [], "no_options": True},
                "call_error": RuntimeError("yf"),
            },
            id="status_error",
        ),
    ],
)
@pytest.mark.asyncio
async def test_fetch_failures_never_confirm(kwargs: dict[str, Any]) -> None:
    # 即使 ticker 帶有有效報價，抓取失敗也不得確認
    result, _ = await _fetch(ticker=_ticker(underlying={"symbol": "NVDA"}), **kwargs)
    assert result == []
    assert mds.is_confirmed_no_options("NVDA") is False

    # 既有確認不受失敗影響
    _confirm()
    await _fetch(**kwargs)
    assert mds.is_confirmed_no_options("NVDA") is True


@pytest.mark.asyncio
async def test_known_expiries_block_confirmation() -> None:
    mds._option_expiries_cache["NVDA"] = (["2026-10-16"], 0.0)  # 已過期
    await _fetch(edge_body=_MARKED)
    assert mds.is_confirmed_no_options("NVDA") is False


@pytest.mark.asyncio
async def test_non_empty_result_clears_confirmation() -> None:
    _confirm()
    result, _ = await _fetch(
        edge_body={"status": "success", "data": ["2027-01-15"]},
    )
    assert result == ["2027-01-15"]
    assert mds.is_confirmed_no_options("NVDA") is False


@pytest.mark.asyncio
async def test_confirmation_expires_after_ttl() -> None:
    await _fetch(edge_body=_MARKED)
    now = time.time()
    with patch(_OPT + "time.time", return_value=now + 43100):
        assert options.is_confirmed_no_options("NVDA") is True
    with patch(_OPT + "time.time", return_value=now + 43300):
        assert options.is_confirmed_no_options("NVDA") is False


# ── 雷達 ─────────────────────────────────────────────────────────


def _bare_rows(
    radar: Optional[dict[str, Any]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """沒有任何期權跡象的 kv 快取（移除 `_rows` 預設的 UOA）。"""
    rows = _rows(radar, extra=extra)
    if not extra or "uoa_NVDA" not in extra:
        del rows["uoa_NVDA"]
    return rows


async def _fast(
    rows: dict[str, Any],
    rth: bool = True,
    market_cache: Optional[dict[str, Any]] = None,
    gex_fetch: Optional[AsyncMock] = None,
) -> Any:
    fetch = gex_fetch or AsyncMock(return_value=_empty_gex_fallback())
    detect = AsyncMock(side_effect=RuntimeError("無到期日"))
    with _rth_patches(fetch), patch(_UOA_DETECT, new=detect):
        with patch(
            "market_analysis.index_microstructure._gex_session_is_regular",
            return_value=rth,
        ):
            data = await _run_fast(rows, market_cache or {})
        await _drain_loop()
    return data


async def _slow(
    rth: bool,
    max_pain: float = 0.0,
    gex: Optional[dict[str, Any]] = None,
    rows: Optional[dict[str, Any]] = None,
    market_cache: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    with (
        patch(
            "market_analysis.index_microstructure._gex_session_is_regular",
            return_value=rth,
        ),
        patch(
            "cogs.unified_terminal.radar_data._fetch_rth_session_vwap",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "cogs.unified_terminal.radar_data._load_symbol_caches",
            return_value=(_kv(rows or {}), market_cache or {}, None),
        ),
    ):
        run = await _run_slow(
            {"max_pain": max_pain},
            gex=gex or _empty_gex_fallback(),
            uoa_error=RuntimeError("無到期日"),
        )
        await asyncio.sleep(0)
    result: dict[str, Any] = run["result"]
    return result


def _kv(rows: dict[str, Any]) -> Any:
    from cogs.unified_terminal.radar_data import _KvSnapshot

    return _KvSnapshot(rows)


def _labels(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(s.label for s in assess_radar_row(row).sources)


def _rendered(row: dict[str, Any]) -> str:
    embeds = build_radar_scan_embed([row], "核心 AI", user_id=1)
    return "\n".join(
        f"{e.title}\n" + "\n".join(f"{f.name}\n{f.value}" for f in e.fields)
        for e in embeds
    )


def _assert_exempt(row: dict[str, Any]) -> None:
    assert row["gex_missing"] is False
    assert row["uoa_unpolled"] is False
    assert row["uoa_fetch_failed"] is False
    assert row["gex_metrics"]["_is_stale_cache"] is False
    assert row["gex_profile_data"]["_is_stale_cache"] is False
    assert not {"GEX", "UOA"} & set(_labels(row))


@pytest.mark.asyncio
async def test_fast_path_confirmed_symbol_not_flagged() -> None:
    _confirm()
    fetch = AsyncMock(return_value=_empty_gex_fallback())
    # 全零 GEX 的舊快取列與舊快照：不得因年齡而列為過期
    rows = _bare_rows(
        {"net_gex": 0.0}, extra={"gex_metrics_NVDA": {"data": {}, "timestamp": 1.0}}
    )
    data = await _fast(rows, gex_fetch=fetch)
    _assert_exempt(data)
    assert data["_freshness"]["gex_age_seconds"] is None
    # 盤中不再觸發 GEX 自癒
    fetch.assert_not_called()
    # 豁免不改變到期日抓取的回傳值
    result, _ = await _fetch(edge_body=_MARKED)
    assert result == []


@pytest.mark.asyncio
async def test_slow_path_confirmed_symbol_not_flagged() -> None:
    _confirm()
    data = await _slow(rth=True)
    _assert_exempt(data)


@pytest.mark.asyncio
async def test_unconfirmed_symbol_still_flagged() -> None:
    fast = await _fast(_bare_rows())
    assert fast["gex_missing"] is True
    assert fast["uoa_unpolled"] is True
    assert {"GEX", "UOA"} <= set(_labels(fast))

    slow = await _slow(rth=True)
    assert slow["gex_missing"] is True
    assert slow["uoa_fetch_failed"] is True
    assert {"GEX", "UOA"} <= set(_labels(slow))


@pytest.mark.parametrize("path", ["fast", "slow"])
@pytest.mark.asyncio
async def test_off_session_confirmed_symbol_not_flagged(path: str) -> None:
    _confirm()
    # 慢速路徑盤外拿到的實際形態：帶過期與 RTH 鎖定標記的全零 fallback
    fallback = {**_empty_gex_fallback(), "_is_stale_cache": True, "_rth_locked": True}
    data = await (
        _fast(_bare_rows(), rth=False) if path == "fast" else _slow(False, gex=fallback)
    )
    assert data["is_rth"] is False
    assert data["gex_rth_snapshot_ok"] is None
    _assert_exempt(data)
    # 補上多週期動能，排除與期權無關的「MTF 缺失」降級
    entry = {"momentum": 1.0, "momentum_color": "LightBlue", "is_squeezing": False}
    text = _rendered({**data, "psq_matrix": {"D": entry, "15m": entry}})
    # 戰術標籤不得被降級／逾時覆寫，也不得有逐列 🕓 警示
    # （頁尾圖例本身含「快取逾時」字樣，故比對標籤與警示的完整形式）
    for marker in (
        "GEX 缺失",
        "非最近 RTH 快照",
        "UOA 抓取失敗",
        "UOA 尚未抓取",
        "數據降級",
        "（快取逾時）",
        "（等待補抓）",
        "• 🕓",
    ):
        assert marker not in text


@pytest.mark.parametrize(
    ("extra", "market_cache"),
    [
        pytest.param({"uoa_NVDA": [{"strike": 100}]}, None, id="uoa"),
        pytest.param(None, {"expiry": "2026-10-16"}, id="mc_expiry"),
        pytest.param(None, {"max_pain": 100.0, "expiry": "WEEKLY"}, id="mc_max_pain"),
        pytest.param(
            {"gex_metrics_NVDA": {"data": {"call_wall": 1.0}, "timestamp": 1.0}},
            None,
            id="gex_kv",
        ),
    ],
)
@pytest.mark.parametrize("path", ["fast", "slow"])
@pytest.mark.asyncio
async def test_stored_option_evidence_blocks_exemption(
    path: str,
    extra: Optional[dict[str, Any]],
    market_cache: Optional[dict[str, Any]],
) -> None:
    _confirm()
    mds._option_expiries_cache.clear()
    # 本輪抓到的是全零值，已存的紀錄仍是期權存在證據
    rows = _bare_rows(extra=extra)
    data = await (
        _fast(rows, rth=False, market_cache=market_cache)
        if path == "fast"
        else _slow(False, rows=rows, market_cache=market_cache)
    )
    assert data["gex_missing"] is True


@pytest.mark.parametrize(
    ("snapshot", "exempt"),
    [
        pytest.param({"put_wall_strike": 140.0}, False, id="put_wall"),
        pytest.param({"call_wall_strike": 160.0}, False, id="call_wall"),
        pytest.param({"net_gex": -5.0}, False, id="net_gex"),
        pytest.param(
            {"put_wall_strike": 0.0, "call_wall_strike": 0.0, "net_gex": 0.0},
            True,
            id="all_zero",
        ),
    ],
)
@pytest.mark.asyncio
async def test_slow_path_snapshot_walls_block_exemption(
    snapshot: dict[str, Any], exempt: bool
) -> None:
    _confirm()
    data = await _slow(rth=True, rows=_bare_rows(snapshot))
    assert data["gex_missing"] is not exempt
