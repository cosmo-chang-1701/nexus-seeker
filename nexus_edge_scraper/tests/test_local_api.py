from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import logging
from typing import Any
from unittest.mock import patch, MagicMock, AsyncMock
import os
import tempfile
import httpx
import pytest
from fastapi.testclient import TestClient

import database
from local_api import app

client = TestClient(app)


# Mock async context manager for Playwright
class AsyncContextManagerMock:
    async def __aenter__(self) -> Any:
        mock_p = MagicMock()
        mock_browser = AsyncMock()
        # Raise exception inside the try...except block (new_context)
        mock_browser.new_context.side_effect = Exception("Mock context failure")
        mock_p.chromium.launch = AsyncMock(return_value=mock_browser)
        return mock_p

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass


def test_scrape_gex_fallback() -> None:
    # Mock playwright to fail at context creation inside try-except.
    # scrape_gex() lives in local_api.macro and imports async_playwright at
    # module level there, so the patch target must be local_api.macro, not
    # the top-level local_api package (which only re-exports a snapshot of
    # the name taken at package-import time).
    with patch(
        "local_api.macro.async_playwright", return_value=AsyncContextManagerMock()
    ):
        response = client.get("/api/v1/scrape/macro/gex")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        # Verify fallback values
        assert data["data"]["spy_spot"] == 510.0
        assert data["data"]["gamma_flip"] == 515.0
        assert data["data"]["put_wall"] == 505.0


def test_scrape_gex_launch_failure_returns_fallback() -> None:
    # Playwright 啟動瀏覽器失敗（Chromium 版本不符）時，路由不得拋出 500
    mock_p = MagicMock()
    mock_p.chromium.launch = AsyncMock(
        side_effect=Exception("Executable doesn't exist")
    )
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=mock_p)
    cm.__aexit__ = AsyncMock(return_value=False)
    with patch("local_api.macro.async_playwright", return_value=cm):
        response = client.get("/api/v1/scrape/macro/gex")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "success"
        assert body["data"]["is_fallback"] is True


def test_find_gamma_flip_finds_zero_crossing() -> None:
    from local_api.macro import find_gamma_flip

    spot = 500.0
    chain = [
        {"strike": 480.0, "oi": 5000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": False},
        {"strike": 490.0, "oi": 3000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": False},
        {"strike": 510.0, "oi": 3000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": True},
        {"strike": 520.0, "oi": 5000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": True},
    ]
    flip = find_gamma_flip(spot, chain)
    assert 480.0 < flip < 520.0


def test_find_gamma_flip_rejects_tail_noise_crossing() -> None:
    """尾端雜訊交叉：現價到尾端之間沒有實質交叉時，不得把 BS 尾端的符號變化當翻轉線。

    情境（2026-10-14 SPY 778.01 → 834.48 的縮影）：Put 主導的區間內總 GEX 為負，
    僅一檔高 IV、低 OI 的深價外 Call 讓 500→530 之間（約 517.6）符號翻正，但該側
    |G| 不到全區峰值的 1%，屬數值尾端雜訊；修正前會回傳約 517.6，修正後應回傳
    0.0 交由 core 缺值路徑處理。
    """
    from local_api.macro import calculate_total_gex, find_gamma_flip

    t = 2.0 / 365.0
    chain = [
        {"strike": 500.0, "oi": 10000, "iv": 0.10, "t": t, "is_call": False},
        {"strike": 495.0, "oi": 8000, "iv": 0.10, "t": t, "is_call": False},
        {"strike": 560.0, "oi": 5, "iv": 1.50, "t": t, "is_call": True},
    ]
    # 前置斷言：500 與 530 之間確有符號變化，但 530 側量級遠小於現價處
    assert calculate_total_gex(500.0, chain) < 0 < calculate_total_gex(530.0, chain)
    assert abs(calculate_total_gex(530.0, chain)) < 0.01 * abs(
        calculate_total_gex(500.0, chain)
    )
    assert find_gamma_flip(500.0, chain) == 0.0


def test_find_gamma_flip_keeps_material_crossing_over_tail_noise() -> None:
    """合法交叉保留：網格下緣另有高 IV 深價外 Call 造成的尾端雜訊交叉時，
    仍應回傳 480–520 之間的合法翻轉線。"""
    from local_api.macro import calculate_total_gex, find_gamma_flip

    t = 10.0 / 365.0
    chain = [
        {"strike": 480.0, "oi": 5000, "iv": 0.20, "t": t, "is_call": False},
        {"strike": 490.0, "oi": 3000, "iv": 0.20, "t": t, "is_call": False},
        {"strike": 510.0, "oi": 3000, "iv": 0.20, "t": t, "is_call": True},
        {"strike": 520.0, "oi": 5000, "iv": 0.20, "t": t, "is_call": True},
        {"strike": 400.0, "oi": 5, "iv": 1.50, "t": t, "is_call": True},
    ]
    # 前置斷言：410 與 420 之間存在尾端符號變化，且量級遠小於網格峰值
    g_lo, g_hi = (calculate_total_gex(p, chain) for p in (410.0, 420.0))
    assert g_lo * g_hi < 0
    grid_peak = max(
        abs(calculate_total_gex(400.0 + 2.0 * i, chain)) for i in range(101)
    )
    assert max(abs(g_lo), abs(g_hi)) < 0.01 * grid_peak
    flip = find_gamma_flip(500.0, chain)
    assert 480.0 < flip < 520.0


def test_find_gamma_flip_no_crossing_returns_zero_not_spot() -> None:
    """P1: 找不到零交叉點時，不得退回 spot_price (造成閃爍)，而必須回傳 0.0。"""
    from local_api.macro import find_gamma_flip

    spot = 500.0
    chain = [
        {"strike": 480.0, "oi": 5000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": True},
        {"strike": 520.0, "oi": 5000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": True},
    ]
    flip = find_gamma_flip(spot, chain)
    assert flip == 0.0
    assert flip != spot


def test_find_gamma_flip_empty_or_invalid_chain_returns_zero() -> None:
    from local_api.macro import find_gamma_flip

    assert find_gamma_flip(500.0, []) == 0.0
    assert (
        find_gamma_flip(
            0.0,
            [{"strike": 500.0, "oi": 100, "iv": 0.2, "t": 0.1, "is_call": True}],
        )
        == 0.0
    )


def test_find_gamma_flip_all_calls_deep_otm_underflow_returns_zero() -> None:
    """邊界防禦：當期權鏈全為 Call 且存在深度價外導致 BS 尾端 underflow 為 0.0 時，
    演算法不得將 0.0*0.0<=0 誤判為翻轉線，必須正確回傳 0.0。"""
    from local_api.macro import find_gamma_flip

    spot = 500.0
    chain = [
        {"strike": 700.0, "oi": 5000, "iv": 0.20, "t": 2.0 / 365.0, "is_call": True},
    ]
    assert find_gamma_flip(spot, chain) == 0.0


def test_find_gamma_flip_all_zero_oi_returns_zero() -> None:
    """邊界防禦：全鏈合約未平倉均為 0 (GEX 恆為 0.0) 時，必須回傳 0.0 而非下邊界。"""
    from local_api.macro import find_gamma_flip

    spot = 500.0
    chain = [
        {"strike": 500.0, "oi": 0, "iv": 0.20, "t": 2.0 / 365.0, "is_call": True},
    ]
    assert find_gamma_flip(spot, chain) == 0.0


def test_find_gamma_flip_all_puts_returns_zero() -> None:
    """邊界防禦：全鏈合約均為 Put (GEX 恆負)，無做市商轉正點，必須回傳 0.0。"""
    from local_api.macro import find_gamma_flip

    spot = 500.0
    chain = [
        {"strike": 480.0, "oi": 5000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": False},
        {"strike": 520.0, "oi": 5000, "iv": 0.20, "t": 10.0 / 365.0, "is_call": False},
    ]
    assert find_gamma_flip(spot, chain) == 0.0


def test_find_gamma_flip_multiple_crossings_picks_closest_to_spot() -> None:
    """最近距離選取：若存在多次局部零交叉，優先選取距現價最近者。"""
    from local_api.macro import find_gamma_flip

    spot = 500.0
    # 構造在 430 與 498 兩處各有零交叉的鏈
    # 430 附近：420 Put, 440 Call
    # 498 附近：490 Put, 510 Call (更接近 spot=500.0)
    chain = [
        {"strike": 420.0, "oi": 8000, "iv": 0.20, "t": 15.0 / 365.0, "is_call": False},
        {"strike": 440.0, "oi": 8000, "iv": 0.20, "t": 15.0 / 365.0, "is_call": True},
        {"strike": 490.0, "oi": 6000, "iv": 0.20, "t": 15.0 / 365.0, "is_call": False},
        {"strike": 510.0, "oi": 6000, "iv": 0.20, "t": 15.0 / 365.0, "is_call": True},
    ]
    flip = find_gamma_flip(spot, chain)
    assert abs(flip - spot) < abs(430.0 - spot)


@pytest.mark.asyncio
async def test_fetch_fred_series_parses_newest_first_from_series_api_with_default_ua() -> (
    None
):
    from local_api.macro import _FRED_OBSERVATION_TZ, _fetch_fred_series, _today_et

    captured: dict[str, Any] = {}
    today_et = _today_et()
    d_old = today_et - timedelta(days=400)
    d_1 = today_et - timedelta(days=10)
    d_2 = today_et - timedelta(days=9)
    d_3 = today_et - timedelta(days=8)
    d_4 = today_et - timedelta(days=7)

    def _ms(d: date) -> int:
        return int(
            datetime(d.year, d.month, d.day, tzinfo=_FRED_OBSERVATION_TZ).timestamp()
            * 1000
        )

    payload = {
        "status": "true",
        "observations": [
            [
                [_ms(d_old), 50.0],
                [_ms(d_1), 100.5],
                [_ms(d_2), None],
                [_ms(d_3), float("nan")],
                [_ms(d_4), 200.25],
            ]
        ],
    }

    async def fake_get(
        self: httpx.AsyncClient,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        captured["url"] = url
        captured["params"] = params
        captured["explicit_headers"] = headers
        captured["client_ua"] = self.headers.get("User-Agent", "")
        req = httpx.Request("GET", url, params=params)
        return httpx.Response(
            200, text=json.dumps(payload, allow_nan=True), request=req
        )

    with patch("httpx.AsyncClient.get", new=fake_get):
        result = await _fetch_fred_series("RRPONTSYD")

    assert captured["url"] == "https://fred.stlouisfed.org/graph/api/series/"
    assert captured["params"] == {"id": "RRPONTSYD", "obs": "true"}
    assert captured["explicit_headers"] is None
    assert "Chrome" not in captured["client_ua"]
    assert "Mozilla" not in captured["client_ua"]
    assert captured["client_ua"].startswith("python-httpx")
    assert result == [(d_4.isoformat(), 200.25), (d_1.isoformat(), 100.5)]


@pytest.mark.asyncio
async def test_fetch_fred_series_uses_et_date_across_utc_midnight() -> None:
    """UTC 已跨日後（例如 2026-10-12 01:30 UTC），FRED 起始日仍須以美東日期 2026-10-11 推算。"""
    from local_api.macro import _FRED_OBSERVATION_TZ, _fetch_fred_series

    utc_moment = datetime(2026, 10, 12, 1, 30, tzinfo=timezone.utc)
    captured: dict[str, Any] = {}

    class _FakeDatetime:
        @staticmethod
        def now(tz: ZoneInfo | None = None) -> datetime:
            assert tz is not None and tz.key == "America/New_York"
            return utc_moment.astimezone(tz)

    def _ms(y: int, m: int, d: int) -> int:
        return int(datetime(y, m, d, tzinfo=_FRED_OBSERVATION_TZ).timestamp() * 1000)

    payload = {
        "status": "true",
        "observations": [
            [
                [_ms(2026, 9, 30), 140.0],
                [
                    _ms(2026, 10, 1),
                    150.0,
                ],  # 僅 ET 基準 (2026-10-11 - 10d = 10-01) 會保留
                [_ms(2026, 10, 9), 160.0],
            ]
        ],
    }

    async def fake_get(
        self: httpx.AsyncClient,
        url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        captured["params"] = params
        return httpx.Response(
            200,
            text=json.dumps(payload),
            request=httpx.Request("GET", url, params=params),
        )

    with (
        patch("local_api.macro.datetime", _FakeDatetime),
        patch("httpx.AsyncClient.get", new=fake_get),
    ):
        result = await _fetch_fred_series("RRPONTSYD", lookback_days=10)

    assert captured["params"] == {"id": "RRPONTSYD", "obs": "true"}
    assert result == [("2026-10-09", 160.0), ("2026-10-01", 150.0)]


@pytest.mark.asyncio
async def test_fetch_fred_series_logs_warning_on_http_error_and_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from local_api.macro import _fetch_fred_series

    async def fake_http_503(
        self: httpx.AsyncClient,
        url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        return httpx.Response(503, request=httpx.Request("GET", url, params=params))

    with (
        caplog.at_level(logging.WARNING),
        patch("httpx.AsyncClient.get", new=fake_http_503),
    ):
        res_503 = await _fetch_fred_series("WALCL")

    assert res_503 == []
    assert any(
        r.levelno == logging.WARNING and "WALCL" in r.message and "503" in r.message
        for r in caplog.records
    )

    caplog.clear()

    async def fake_timeout(
        self: httpx.AsyncClient,
        url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with (
        caplog.at_level(logging.WARNING),
        patch("httpx.AsyncClient.get", new=fake_timeout),
    ):
        res_exc = await _fetch_fred_series("DTB3")

    assert res_exc == []
    assert any(
        r.levelno == logging.WARNING and "DTB3" in r.message for r in caplog.records
    )


def test_scrape_core_macro_metrics_no_playwright_and_falls_back_on_error() -> None:
    with (
        patch("local_api.macro.async_playwright") as mock_pw,
        patch("httpx.AsyncClient.get", side_effect=Exception("network error")),
    ):
        response = client.get("/api/v1/scrape/macro/core_metrics")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        # 整批失敗：各欄位未知 (None)，並標示 is_fallback，不以常數冒充
        assert data["data"]["rrp"] is None
        assert data["data"]["sahm_rule"] is None
        assert data["data"]["sahm_rule_date"] is None
        assert data["data"]["fear_greed"] is None
        assert data["data"]["is_fallback"] is True
        mock_pw.assert_not_called()


def test_scrape_core_macro_metrics_returns_sahm_rule_date() -> None:
    """成功路徑：sahm_rule_date 取最新一列日期的 YYYY-MM，且不啟動 Playwright。"""

    async def fake_series(
        series_id: str, client: Any = None, **_kwargs: Any
    ) -> list[tuple[str, float]]:
        if series_id == "SAHMREALTIME":
            return [("2026-09-01", 0.0), ("2026-08-01", 0.03)]
        return [("2026-10-01", 4.3)]

    with (
        patch("local_api.macro.async_playwright") as mock_pw,
        patch("local_api.macro._fetch_fred_series", side_effect=fake_series),
        patch("httpx.AsyncClient.get", side_effect=Exception("no network")),
    ):
        response = client.get("/api/v1/scrape/macro/core_metrics")
    data = response.json()["data"]
    assert data["sahm_rule"] == 0.0
    assert data["sahm_rule_date"] == "2026-09"
    assert data["is_fallback"] is False
    mock_pw.assert_not_called()


def test_scrape_liquidity_no_playwright_and_falls_back_on_error() -> None:
    with (
        patch("local_api.macro.async_playwright") as mock_pw,
        patch("httpx.AsyncClient.get", side_effect=Exception("network error")),
    ):
        response = client.get("/api/v1/scrape/macro/liquidity")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["data"]["ted_spread"] is None
        assert data["data"]["is_fallback"] is True
        mock_pw.assert_not_called()


def test_scrape_liquidity_ted_uses_cp_minus_tbill_on_common_date() -> None:
    """TED = DCPF3M − DTB3，取兩序列共同的最新日期（DCPF3M 最新一筆尚無對應 DTB3）。"""
    series = {
        "DCPF3M": [("2026-10-01", 4.40), ("2026-09-30", 4.35), ("2026-09-29", 4.30)],
        "DTB3": [("2026-09-30", 4.10), ("2026-09-29", 4.05)],
        "BAMLH0A0HYM2": [("2026-10-01", 3.05)],
    }

    async def fake_fetch(
        series_id: str, client: Any = None, **_kwargs: Any
    ) -> list[tuple[str, float]]:
        return series[series_id]

    with (
        patch("local_api.macro.async_playwright") as mock_pw,
        patch("local_api.macro._fetch_fred_series", side_effect=fake_fetch),
    ):
        response = client.get("/api/v1/scrape/macro/liquidity")

    data = response.json()["data"]
    assert data["is_fallback"] is False
    assert data["ted_as_of"] == "2026-09-30"
    assert data["cp_fin_3m"] == 4.35
    assert data["dtb3"] == 4.10
    assert data["ted_spread"] == 0.25
    assert data["high_yield_spread"] == 3.05
    mock_pw.assert_not_called()


def test_scrape_liquidity_no_common_date_is_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fake_fetch(
        series_id: str, client: Any = None, **_kwargs: Any
    ) -> list[tuple[str, float]]:
        return {"DCPF3M": [("2026-10-01", 4.4)], "DTB3": [("2026-09-30", 4.1)]}.get(
            series_id, []
        )

    with (
        caplog.at_level(logging.WARNING),
        patch("local_api.macro.async_playwright") as mock_pw,
        patch("local_api.macro._fetch_fred_series", side_effect=fake_fetch),
    ):
        response = client.get("/api/v1/scrape/macro/liquidity")

    data = response.json()["data"]
    assert data["ted_spread"] is None
    assert data["is_fallback"] is True
    mock_pw.assert_not_called()
    assert any(
        r.levelno == logging.WARNING and "DCPF3M" in r.message and "DTB3" in r.message
        for r in caplog.records
    )


def test_scrape_fedwatch_realtime_zq_calculation() -> None:
    import pandas as pd

    mock_df_meeting = pd.DataFrame({"Close": [96.33]}, index=[pd.Timestamp.now()])
    mock_df_prior = pd.DataFrame({"Close": [96.3675]}, index=[pd.Timestamp.now()])
    mock_df_irx = pd.DataFrame({"Close": [3.70]}, index=[pd.Timestamp.now()])

    def mock_ticker(sym: str) -> MagicMock:
        t = MagicMock()
        if sym == "^IRX":
            t.history.return_value = mock_df_irx
        elif "ZQQ" in sym:
            t.history.return_value = mock_df_prior
        else:
            t.history.return_value = mock_df_meeting
        return t

    with (
        patch("yfinance.Ticker", side_effect=mock_ticker),
        patch("local_api.macro._fetch_effr", return_value=(3.88, 3.75, 4.00)),
        # 斷言數值以下一次會議 = 2026-09-16 推導 (days_in_month=30、d_prior=16)，
        # 固定今天日期，避免真實日期越過會議日後測試失效。
        patch("local_api.macro._fedwatch_today", return_value=date(2026, 9, 16)),
    ):
        response = client.get("/api/v1/scrape/macro/fedwatch")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        res_data = data["data"]
        assert res_data["source"] == "CME 30-Day Fed Funds Futures (ZQ)"
        assert res_data["prob_maintain"] == 67.9
        assert res_data["prob_hike"] == 32.1
        assert res_data["prob_cut"] == 0.0
        assert res_data["decision"] == "maintain"
        # 未跨過一整碼邊界 (32.1% < 100%)：不應觸發 ladder 飽和旗標，
        # prob_hike_25 應等於聚合值本身，prob_hike_50 維持 0.0
        assert res_data["ladder_saturated"] is False
        assert res_data["prob_hike_25"] == 32.1
        assert res_data["prob_hike_50"] == 0.0
        assert res_data["prob_cut_25"] == 0.0
        assert res_data["prob_cut_50"] == 0.0
        assert (
            round(
                res_data["prob_maintain"]
                + res_data["prob_hike"]
                + res_data["prob_cut"],
                1,
            )
            == 100.0
        )


def test_scrape_fedwatch_zq_anchors_on_post_month_when_prior_month_has_meeting() -> (
    None
):
    """2026-10-28 會議的前月 9 月本身有 9/16 會議，9 月合約均價混合了會前/會後利率，
    不能當 R_start；應改以無會議的 11 月合約均價作為會後利率 R_end 反推。
    數值取自 2026-10-01 實際收盤：ZQV26 96.115、ZQX26 96.055。"""
    import pandas as pd

    def _df(price: float) -> "pd.DataFrame":
        return pd.DataFrame({"Close": [price]}, index=[pd.Timestamp.now()])

    requested: list[str] = []

    def mock_ticker(sym: str) -> MagicMock:
        requested.append(sym)
        t = MagicMock()
        prices = {
            "^IRX": 3.80,
            "ZQV26.CBT": 96.115,
            "ZQX26.CBT": 96.055,
            # 若誤用 9 月合約當 R_start，會算出荒謬的 +570% 加息
            "ZQU26.CBT": 96.253,
        }
        t.history.return_value = _df(prices[sym])
        return t

    with (
        patch("yfinance.Ticker", side_effect=mock_ticker),
        patch("local_api.macro._fetch_effr", return_value=(3.88, 3.75, 4.00)),
        patch("local_api.macro._fedwatch_today", return_value=date(2026, 10, 2)),
    ):
        response = client.get("/api/v1/scrape/macro/fedwatch")

    res_data = response.json()["data"]
    assert res_data["source"] == "CME 30-Day Fed Funds Futures (ZQ)"
    assert res_data["meeting_date"] == "10/28"
    assert "ZQU26.CBT" not in requested
    # R_end = 100 - 96.055 = 3.945；R_start = (31*3.885 - 3*3.945)/28 ≈ 3.8786
    # delta ≈ +6.64bp → 加息 26.6%
    assert res_data["prob_hike"] == 26.6
    assert res_data["prob_maintain"] == 73.4
    assert res_data["prob_cut"] == 0.0


def test_scrape_fedwatch_zq_ladder_saturation_decomposes_across_buckets() -> None:
    """驗證 ZQ 期貨階梯算式在隱含降息幅度跨過一整碼 (25bp) 邊界時，不會再像修正前
    那樣把 prob_maintain 硬壓成孤立無說明的 0.0、prob_cut 硬壓成孤立無說明的 100.0，
    而是附帶 ladder_saturated 旗標與 prob_cut_25/prob_cut_50 拆解，說明幅度分佈。
    對應使用者回報的「(09/16) 降息確立 (降息 100.0% / 維持 0.0%)」誤導性顯示 bug。

    數學設計：delta_r = days_in_month * (implied_avg - r1) / d_post，
    這裡選用今日 (next_meeting = 2026-09-16，days_in_month=30, d_prior=16,
    d_post=14) 的階梯權重反推出 delta_r = -0.35（介於 -0.25 與 -0.50 之間，
    即 1.4 個 25bp 級距，floor_steps=1，frac=0.4），確保落在
    「已完全定價 1 碼、但 2 碼仍有 40% 部分機率」的情境，而非只是清晰的單一步階。
    """
    import pandas as pd

    r1 = 3.5
    delta_r_target = -0.35
    days_in_month = 30  # next_meeting 為 2026-09-16 (2026年9月)
    d_prior = 16
    d_post = days_in_month - d_prior  # 14
    implied_avg = r1 + delta_r_target * d_post / days_in_month
    latest_price = 100.0 - implied_avg

    mock_df_meeting = pd.DataFrame(
        {"Close": [latest_price]}, index=[pd.Timestamp.now()]
    )
    mock_df_prior = pd.DataFrame({"Close": [100.0 - r1]}, index=[pd.Timestamp.now()])
    mock_df_irx = pd.DataFrame({"Close": [r1]}, index=[pd.Timestamp.now()])

    def mock_ticker(sym: str) -> MagicMock:
        t = MagicMock()
        if sym == "^IRX":
            t.history.return_value = mock_df_irx
        elif "ZQQ" in sym:
            t.history.return_value = mock_df_prior
        else:
            t.history.return_value = mock_df_meeting
        return t

    with (
        patch("yfinance.Ticker", side_effect=mock_ticker),
        patch("local_api.macro._fetch_effr", return_value=(3.88, 3.75, 4.00)),
        # 斷言數值以下一次會議 = 2026-09-16 推導 (days_in_month=30、d_prior=16)，
        # 固定今天日期，避免真實日期越過會議日後測試失效。
        patch("local_api.macro._fedwatch_today", return_value=date(2026, 9, 16)),
    ):
        response = client.get("/api/v1/scrape/macro/fedwatch")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        res_data = data["data"]
        assert res_data["source"] == "CME 30-Day Fed Funds Futures (ZQ)"
        assert res_data["decision"] == "cut"

        # 聚合欄位語意不變：在「只有相鄰兩桶」模型下，跨過一整碼後維持機率確實是 0%，
        # 這本身不是 bug；bug 在於顯示層過去完全沒有幅度不確定性的說明。
        assert res_data["prob_cut"] == 100.0
        assert res_data["prob_maintain"] == 0.0
        assert res_data["prob_hike"] == 0.0

        # 核心修正：飽和旗標 + 兩個相鄰桶都要有意義地分配到機率，而非全部塞在單一桶
        assert res_data["ladder_saturated"] is True
        assert res_data["prob_cut_25"] == 60.0
        assert res_data["prob_cut_50"] == 40.0
        assert res_data["prob_cut_25"] > 0.0
        assert res_data["prob_cut_50"] > 0.0
        assert round(res_data["prob_cut_25"] + res_data["prob_cut_50"], 1) == 100.0
        assert (
            round(
                res_data["prob_maintain"]
                + res_data["prob_hike"]
                + res_data["prob_cut"],
                1,
            )
            == 100.0
        )


def test_scrape_fedwatch_fallback() -> None:
    # Mock yfinance to fail
    with (
        patch("yfinance.Ticker", side_effect=Exception("Mock yfinance failure")),
    ):
        response = client.get("/api/v1/scrape/macro/fedwatch")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["data"]["probability"] == 0.50
        assert data["data"]["prob_maintain"] == 50.0
        assert data["data"]["prob_cut"] == 50.0
        assert data["data"]["decision"] == "maintain"
        assert data["data"]["source"] == "fallback"
        assert data["data"]["current_target"] == ""
        assert data["data"]["ladder_saturated"] is False


def test_scrape_fedwatch_zq_success_never_calls_requests_get() -> None:
    # ZQ 為 Primary：成功時不得再碰 requests.get（已移除外部 xlsx 來源）
    import pandas as pd

    mock_df_meeting = pd.DataFrame({"Close": [96.33]}, index=[pd.Timestamp.now()])
    mock_df_prior = pd.DataFrame({"Close": [96.3675]}, index=[pd.Timestamp.now()])
    mock_df_irx = pd.DataFrame({"Close": [3.70]}, index=[pd.Timestamp.now()])

    def mock_ticker(sym: str) -> MagicMock:
        t = MagicMock()
        if sym == "^IRX":
            t.history.return_value = mock_df_irx
        elif "ZQQ" in sym:
            t.history.return_value = mock_df_prior
        else:
            t.history.return_value = mock_df_meeting
        return t

    with (
        patch("yfinance.Ticker", side_effect=mock_ticker),
        patch("requests.get") as mock_get,
        patch("local_api.macro._fetch_effr", return_value=(3.88, 3.75, 4.00)),
        patch("local_api.macro._fedwatch_today", return_value=date(2026, 9, 16)),
    ):
        response = client.get("/api/v1/scrape/macro/fedwatch")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["source"] == "CME 30-Day Fed Funds Futures (ZQ)"
    assert not mock_get.called


# NOTE: this mocked HTML contains no "Item 7"/"Item 2"/"Item 1A" anchor text
# at all, so under both the old single 10-K-only regex and the new
# per-form-type _FORM_ANCHOR_PATTERNS map, `match` is None and `final_text`
# falls back to text_content[:10000] either way — the "Clean text" assertion
# below is unaffected by the form-type-aware anchor change. The form here
# resolves to "10-Q" (first entry in the mocked `form` list matching
# ["10-K","10-Q","8-K"]), which still takes the unchanged 5-keyword-category
# branch in extract_sections(), so the `sections` assertion is unaffected too.
def test_scrape_sec_fundamental() -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.text = "<html><body><ix:header>Header</ix:header><us-gaap:Revenues>100</us-gaap:Revenues><div>Clean text. Revenue grew by 10% year-over-year.</div></body></html>"
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(
        return_value={
            "filings": {
                "recent": {
                    "form": ["10-Q", "10-K"],
                    "accessionNumber": ["0001-22", "0002-22"],
                    "primaryDocument": ["doc1.htm", "doc2.htm"],
                }
            }
        }
    )

    with (
        patch("local_api._get_sec_cik", new_callable=AsyncMock) as mock_cik,
        patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get,
    ):
        mock_cik.return_value = "0001318605"
        mock_get.return_value = mock_response

        response = client.get("/api/v1/scrape/fundamental/TSLA")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        # The clean logic should remove ix:header and us-gaap and strip to text
        assert "Clean text" in data["data"]["text"]
        # Verify sections are extracted and returned
        assert "sections" in data["data"]
        assert "quarterly_financials" in data["data"]["sections"]
        assert "Revenue grew" in data["data"]["sections"]["quarterly_financials"]


def _mock_sec_submission(forms: list[str]) -> MagicMock:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(
        return_value={
            "filings": {
                "recent": {
                    "form": forms,
                    "accessionNumber": [f"0001-{i}" for i in range(len(forms))],
                    "primaryDocument": [f"doc{i}.htm" for i in range(len(forms))],
                }
            }
        }
    )
    return mock_response


def test_scrape_sec_fundamental_10k_anchor() -> None:
    doc_response = MagicMock()
    doc_response.status_code = 200
    doc_response.text = (
        "<html><body><div>Cover page boilerplate. "
        "Item 7. Management's Discussion and Analysis of Financial Condition. "
        "Full year revenue grew significantly.</div></body></html>"
    )
    doc_response.raise_for_status = MagicMock()

    submission_response = _mock_sec_submission(["10-K"])

    with (
        patch("local_api._get_sec_cik", new_callable=AsyncMock) as mock_cik,
        patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get,
    ):
        mock_cik.return_value = "0001318605"
        mock_get.side_effect = [submission_response, doc_response]

        response = client.get("/api/v1/scrape/fundamental/TSLA")
        data = response.json()
        assert data["status"] == "success"
        assert data["data"]["form_type"] == "10-K"
        assert "Item 7" in data["data"]["text"]
        assert "Cover page boilerplate" not in data["data"]["text"]


def test_scrape_sec_fundamental_10q_anchor_item2() -> None:
    """Regression guard: 10-Qs use 'Item 2' MD&A wording, not 10-K's 'Item 7'."""
    doc_response = MagicMock()
    doc_response.status_code = 200
    doc_response.text = (
        "<html><body><div>Cover page boilerplate. "
        "Item 2. Management's Discussion and Analysis of Financial Condition. "
        "Quarterly revenue grew 10% year-over-year.</div></body></html>"
    )
    doc_response.raise_for_status = MagicMock()

    submission_response = _mock_sec_submission(["10-Q"])

    with (
        patch("local_api._get_sec_cik", new_callable=AsyncMock) as mock_cik,
        patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get,
    ):
        mock_cik.return_value = "0001318605"
        mock_get.side_effect = [submission_response, doc_response]

        response = client.get("/api/v1/scrape/fundamental/TSLA")
        data = response.json()
        assert data["status"] == "success"
        assert data["data"]["form_type"] == "10-Q"
        assert "Item 2" in data["data"]["text"]
        assert "Cover page boilerplate" not in data["data"]["text"]


def test_scrape_sec_fundamental_8k_key_events() -> None:
    doc_response = MagicMock()
    doc_response.status_code = 200
    doc_response.text = (
        "<html><body><div>Cover page boilerplate.\n"
        "Item 5.02. Departure of Directors or Certain Officers\n"
        "The Chief Financial Officer resigned effective immediately."
        "</div></body></html>"
    )
    doc_response.raise_for_status = MagicMock()

    submission_response = _mock_sec_submission(["8-K"])

    with (
        patch("local_api._get_sec_cik", new_callable=AsyncMock) as mock_cik,
        patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get,
    ):
        mock_cik.return_value = "0001318605"
        mock_get.side_effect = [submission_response, doc_response]

        response = client.get("/api/v1/scrape/fundamental/TSLA")
        data = response.json()
        assert data["status"] == "success"
        assert data["data"]["form_type"] == "8-K"
        assert "5.02" in data["data"]["text"]
        # 8-K sections should only carry key_events, none of the 5 legacy categories
        assert "key_events" in data["data"]["sections"]
        assert "5.02" in data["data"]["sections"]["key_events"]
        assert "quarterly_financials" not in data["data"]["sections"]


def test_scrape_macro_calendar_translations() -> None:
    mock_tv_response = MagicMock()
    mock_tv_response.status_code = 200
    mock_tv_response.json.return_value = {
        "status": "ok",
        "result": [
            {
                "title": "Core CPI YoY",
                "date": "2026-06-15T12:30:00.000Z",
            },
            {
                "title": "Non Farm Payrolls",
                "date": "2026-06-05T12:30:00.000Z",
            },
            {
                "title": "Treasury Refunding Announcement",
                "date": "2026-06-01T12:30:00.000Z",
            },
            {
                "title": "Fed Governor Waller Speaks",
                "date": "2026-06-18T14:00:00.000Z",
            },
            {
                # TradingView 現行 API 已將 CPI YoY 重新命名為 Inflation Rate YoY
                "title": "Inflation Rate YoY",
                "date": "2026-06-11T12:30:00.000Z",
                "actual": 3.1,
                "forecast": 3.0,
            },
        ],
    }

    with patch("requests.get", return_value=mock_tv_response):
        response = client.get("/api/v1/macro/calendar?year=2026&month=6")
        assert response.status_code == 200
        events = response.json()
        assert len(events) == 5
        assert events[0]["event_name"] == "核心 CPI 年增率"
        assert events[1]["event_name"] == "非農就業人數"
        assert events[2]["event_name"] == "美財政部季度發債計畫 (QRA)"
        assert events[3]["event_name"] == "聯準會理事 華勒 發言"
        # 已公布事件 (Inflation Rate YoY -> CPI 年增率) 應正確翻譯並帶出 actual/forecast
        assert events[4]["event_name"] == "CPI 年增率"
        assert events[4]["actual_value"] == 3.1
        assert events[4]["forecast_value"] == 3.0
        # 未公布事件不應出現 actual_value/forecast_value key，避免 schema 雜訊
        assert "actual_value" not in events[0]
        assert "forecast_value" not in events[0]


def test_scrape_macro_calendar_omits_actual_for_unreleased_events() -> None:
    mock_tv_response = MagicMock()
    mock_tv_response.status_code = 200
    mock_tv_response.json.return_value = {
        "status": "ok",
        "result": [
            {
                "title": "Core Inflation Rate YoY",
                "date": "2026-07-14T12:30:00.000Z",
                "actual": None,
                "forecast": None,
            },
        ],
    }

    with patch("requests.get", return_value=mock_tv_response):
        response = client.get("/api/v1/macro/calendar?year=2026&month=7")
        assert response.status_code == 200
        events = response.json()
        assert len(events) == 1
        assert events[0]["event_name"] == "核心 CPI 年增率"
        assert "actual_value" not in events[0]
        assert "forecast_value" not in events[0]


def test_scrape_macro_calendar_empty_future_month_returns_200_empty() -> None:
    mock_tv_response = MagicMock()
    mock_tv_response.status_code = 200
    mock_tv_response.json.return_value = {"status": "ok"}

    with patch("requests.get", return_value=mock_tv_response):
        response = client.get("/api/v1/macro/calendar?year=2028&month=12")
        assert response.status_code == 200
        assert response.json() == []


@pytest.mark.parametrize("status_code", [429, 500])
def test_scrape_macro_calendar_upstream_non_200_returns_502(
    status_code: int, caplog: pytest.LogCaptureFixture
) -> None:
    mock_tv_response = MagicMock()
    mock_tv_response.status_code = status_code

    with (
        caplog.at_level(logging.ERROR),
        patch("requests.get", return_value=mock_tv_response),
    ):
        response = client.get("/api/v1/macro/calendar?year=2026&month=7")

    assert response.status_code == 502
    assert any(
        r.levelno == logging.ERROR and str(status_code) in r.message
        for r in caplog.records
    )


def test_scrape_macro_calendar_non_ok_status_returns_502(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_tv_response = MagicMock()
    mock_tv_response.status_code = 200
    mock_tv_response.json.return_value = {"status": "error"}

    with (
        caplog.at_level(logging.ERROR),
        patch("requests.get", return_value=mock_tv_response),
    ):
        response = client.get("/api/v1/macro/calendar?year=2026&month=7")

    assert response.status_code == 502
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_scrape_macro_calendar_request_exception_returns_502(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        caplog.at_level(logging.ERROR),
        patch("requests.get", side_effect=RuntimeError("connection reset")),
    ):
        response = client.get("/api/v1/macro/calendar?year=2026&month=7")

    assert response.status_code == 502
    assert any(
        r.levelno == logging.ERROR and "connection reset" in r.message
        for r in caplog.records
    )


def test_sync_watchlist_symbols_marks_priority_symbols() -> None:
    """POST /api/v1/watchlist/sync 帶入的 priority_symbols 應被正確標記，
    讓背景排程知道哪些標的每輪必抓。此測試使用獨立的暫存 SQLite 檔案，
    避免污染其他測試或真實的 edge_cache.db。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    with patch.object(database, "DB_PATH", path):
        database.init_db()
        try:
            response = client.post(
                "/api/v1/watchlist/sync",
                json={"symbols": ["AAPL", "TSLA"], "priority_symbols": ["NVDA"]},
            )
            assert response.status_code == 200
            data = response.json()
            assert data["status"] == "success"
            assert data["data"] == {"synced": 2, "priority_synced": 1}

            assert database.get_priority_symbols() == ["NVDA"]
            assert database.get_non_priority_symbols() == ["AAPL", "TSLA"]
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


def test_sync_watchlist_symbols_defaults_priority_symbols_to_empty() -> None:
    """priority_symbols 未帶入時應預設為空清單，維持向下相容。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    with patch.object(database, "DB_PATH", path):
        database.init_db()
        try:
            response = client.post("/api/v1/watchlist/sync", json={"symbols": ["AAPL"]})
            assert response.status_code == 200
            assert response.json()["data"] == {"synced": 1, "priority_synced": 0}
            assert database.get_priority_symbols() == []
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


@pytest.mark.asyncio
async def test_fetch_fred_series_uses_official_api_and_redacts_secret_on_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from local_api.macro import _fetch_fred_series

    secret = "edge-fred-secret-456"
    monkeypatch.setenv("FRED_API_KEY", secret)
    captured: dict[str, Any] = {}
    payload = {
        "observations": [
            {"date": "2026-12-16", "value": "."},
            {"date": "2026-12-17", "value": "3.71"},
        ]
    }

    async def fake_get(
        self: httpx.AsyncClient,
        url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        captured["url"] = url
        captured["params"] = params
        return httpx.Response(
            200,
            text=json.dumps(payload),
            request=httpx.Request("GET", url, params=params),
        )

    with patch("httpx.AsyncClient.get", new=fake_get):
        res = await _fetch_fred_series("BAMLH0A0HYM2")

    assert captured["url"] == "https://api.stlouisfed.org/fred/series/observations"
    assert captured["params"]["api_key"] == secret
    assert res == [("2026-12-17", 3.71)]

    async def fake_exc(
        self: httpx.AsyncClient,
        url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        raise RuntimeError(f"failed url={url}?api_key={secret}")

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        patch("httpx.AsyncClient.get", new=fake_exc),
    ):
        res_err = await _fetch_fred_series("BAMLH0A0HYM2")

    assert res_err == []
    assert any(secret not in r.message and "***" in r.message for r in caplog.records)


def _mock_playwright_html(html: str) -> MagicMock:
    mock_page = AsyncMock()
    mock_page.goto = AsyncMock()
    mock_page.wait_for_selector = AsyncMock()
    mock_page.wait_for_timeout = AsyncMock()
    mock_page.content = AsyncMock(return_value=html)
    mock_page.close = AsyncMock()

    mock_ctx = AsyncMock()
    mock_ctx.route = AsyncMock()
    mock_ctx.unroute_all = AsyncMock()
    mock_ctx.new_page = AsyncMock(return_value=mock_page)

    mock_browser = AsyncMock()
    mock_browser.new_context = AsyncMock(return_value=mock_ctx)
    mock_browser.close = AsyncMock()

    mock_p = MagicMock()
    mock_p.chromium.launch = AsyncMock(return_value=mock_browser)

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=mock_p)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _options_table_html(spot: float, rows: list[tuple[str, float, int, str]]) -> str:
    tr_html = "".join(
        f"<tr><td>{name}</td><td>0</td><td>{strike}</td><td>0</td><td>0</td>"
        f"<td>0</td><td>0</td><td>0</td><td>0</td><td>{oi}</td><td>{iv}</td></tr>"
        for name, strike, oi, iv in rows
    )
    return (
        f'<html><body><span data-testid="qsp-price">{spot}</span>'
        f"<table><tr><th>C</th></tr>{tr_html}</table>"
        f"<table><tr><th>P</th></tr></table></body></html>"
    )


def test_scrape_gex_sparse_premarket_oi_returns_fallback() -> None:
    """盤前 Yahoo OI 稀疏（現價±25%內不足 3 檔有效履約價）時，應回傳 is_fallback=True。"""
    html = _options_table_html(
        600.0,
        [("SPY261220C00600000", 600.0, 500, "20.0%")],
    )
    with patch(
        "local_api.macro.async_playwright", return_value=_mock_playwright_html(html)
    ):
        resp = client.get("/api/v1/scrape/macro/gex")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["is_fallback"] is True
    assert data["spy_spot"] == 510.0


def test_scrape_gex_valid_profile_without_crossing_marks_is_fallback() -> None:
    """剖面有效但 0DTE 區間無零交叉（gamma_flip=0）時，必須帶上 is_fallback=True。"""
    html = _options_table_html(
        600.0,
        [
            ("SPY261220C00590000", 590.0, 5000, "20.0%"),
            ("SPY261220C00600000", 600.0, 8000, "20.0%"),
            ("SPY261220C00610000", 610.0, 5000, "20.0%"),
        ],
    )
    with patch(
        "local_api.macro.async_playwright", return_value=_mock_playwright_html(html)
    ):
        resp = client.get("/api/v1/scrape/macro/gex")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["spy_spot"] == 600.0
    assert data["gamma_flip"] == 0.0
    assert data["is_fallback"] is True
