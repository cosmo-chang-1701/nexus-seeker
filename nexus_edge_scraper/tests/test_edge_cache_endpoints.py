from typing import Generator
import os
import tempfile

import pytest
from fastapi.testclient import TestClient

import database
from local_api import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolated_db(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    monkeypatch.setattr(database, "DB_PATH", path)
    database.init_db()
    yield
    try:
        os.remove(path)
    except OSError:
        pass


def test_watchlist_sync_upserts_tracked_symbols() -> None:
    response = client.post(
        "/api/v1/watchlist/sync", json={"symbols": ["aapl", "TSLA", "aapl"]}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["data"]["synced"] == 3
    assert database.get_tracked_symbols() == ["AAPL", "TSLA"]


def test_watchlist_sync_rejects_missing_body() -> None:
    response = client.post("/api/v1/watchlist/sync", json={})
    assert response.status_code == 422


def test_get_cached_gex_miss_returns_error_status() -> None:
    response = client.get("/api/v1/cache/gex/AAPL")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"


def test_get_cached_gex_hit_returns_snapshot_with_age() -> None:
    database.save_gex_snapshot(
        "AAPL",
        spot=230.5,
        net_gex=1234.5,
        call_wall=240.0,
        put_wall=220.0,
        gex_profile={"220.0": 500.0},
    )
    response = client.get("/api/v1/cache/gex/aapl")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["data"]["spot"] == 230.5
    assert data["data"]["call_wall"] == 240.0
    assert data["data"]["gex_profile"] == {"220.0": 500.0}
    assert isinstance(data["age_seconds"], float)
    assert data["age_seconds"] >= 0.0


def test_get_cached_gex_returns_expiry() -> None:
    database.save_gex_snapshot("AAPL", 230.5, 1.0, 240.0, 220.0, {}, "2026-11-20")
    data = client.get("/api/v1/cache/gex/AAPL").json()["data"]
    assert data["expiry"] == "2026-11-20"
    assert data["call_wall"] == 240.0

    database.save_gex_snapshot("TSLA", 230.5, 1.0, 240.0, 220.0, {})
    data = client.get("/api/v1/cache/gex/TSLA").json()["data"]
    assert data["expiry"] is None


def test_get_cached_option_chain_miss_returns_error_status() -> None:
    response = client.get("/api/v1/cache/options/AAPL/chain")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"


def test_get_cached_option_chain_hit_returns_snapshot() -> None:
    calls = [{"strike": 230.0, "openInterest": 100}]
    puts = [{"strike": 220.0, "openInterest": 50}]
    database.save_option_chain_snapshot("AAPL", "2026-09-18", calls, puts)

    response = client.get("/api/v1/cache/options/aapl/chain")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["data"]["expiry"] == "2026-09-18"
    assert data["data"]["calls"] == calls
    assert data["data"]["puts"] == puts

    response_by_expiry = client.get(
        "/api/v1/cache/options/aapl/chain", params={"expiry": "2026-09-18"}
    )
    assert response_by_expiry.json()["status"] == "success"

    response_wrong_expiry = client.get(
        "/api/v1/cache/options/aapl/chain", params={"expiry": "1999-01-01"}
    )
    assert response_wrong_expiry.json()["status"] == "error"


def test_scrape_symbol_gex_endpoint_still_delegates_to_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即時端點應仍可正常運作，且回傳形狀與過去一致 (status/data envelope)。"""
    import local_api

    async def _fake_core(symbol: str, browser: object) -> dict:
        return {
            "spot": 100.0,
            "net_gex": 1.0,
            "call_wall": 110.0,
            "put_wall": 90.0,
            "gex_profile": {},
        }

    # scrape_symbol_gex() lives in local_api.macro and imports
    # scrape_symbol_gex_core/async_playwright at module level there, so both
    # patches must target local_api.macro, not the top-level local_api
    # package (which only re-exports a snapshot taken at package-import time).
    monkeypatch.setattr(local_api.macro, "scrape_symbol_gex_core", _fake_core)

    class _FakeBrowser:
        async def close(self) -> None:
            pass

    class _FakeChromium:
        async def launch(self, **kwargs: object) -> "_FakeBrowser":
            return _FakeBrowser()

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakeAsyncPlaywrightCtx:
        async def __aenter__(self) -> "_FakePlaywright":
            return _FakePlaywright()

        async def __aexit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(
        local_api.macro, "async_playwright", lambda: _FakeAsyncPlaywrightCtx()
    )

    response = client.get("/api/v1/scrape/options/AAPL/gex")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["data"]["spot"] == 100.0


def test_get_gex_history_paginates() -> None:
    import zlib

    conn = database._get_connection()
    try:
        for minute in (0, 15, 30):
            conn.execute(
                "INSERT INTO gex_snapshot_history (symbol, bucket_ts, spot, gex_profile_z) "
                "VALUES (?, ?, ?, ?)",
                (
                    "AAPL",
                    f"2026-03-02T15:{minute:02d}:00Z",
                    float(minute),
                    zlib.compress(b'{"100": 1.0}'),
                ),
            )
        conn.commit()
    finally:
        conn.close()

    first = client.get("/api/v1/cache/gex/history/aapl", params={"limit": 2}).json()
    assert first["status"] == "success"
    assert [r["spot"] for r in first["data"]] == [0.0, 15.0]
    assert first["data"][0]["gex_profile"] == {"100": 1.0}
    assert first["next_since"]

    second = client.get(
        "/api/v1/cache/gex/history/AAPL",
        params={"limit": 2, "since": first["next_since"]},
    ).json()
    assert [r["spot"] for r in second["data"]] == [30.0]
    assert second["next_since"] is None


def test_cached_option_chain_with_nan_returns_null() -> None:
    """快照內含 NaN（yfinance 無成交履約價常見）時不得 500，NaN 轉 null。"""
    database.save_option_chain_snapshot(
        "AAPL",
        "2026-10-16",
        [{"strike": 100.0, "volume": float("nan"), "bid": 1.2}],
        [{"strike": 100.0, "openInterest": float("inf")}],
    )
    response = client.get("/api/v1/cache/options/AAPL/chain")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["data"]["calls"][0] == {"strike": 100.0, "volume": None, "bid": 1.2}
    assert data["data"]["puts"][0]["openInterest"] is None


def test_cache_endpoint_includes_pin_noise_field() -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {})
    data = client.get("/api/v1/cache/gex/AAPL").json()["data"]
    assert "pin_noise" in data and data["pin_noise"] is None

    database.save_pin_noise("AAPL", {"schema": 1, "complete": False})
    data = client.get("/api/v1/cache/gex/AAPL").json()["data"]
    assert data["pin_noise"] == {"schema": 1, "complete": False}


@pytest.mark.parametrize("split", [(2.5, -1.5), (None, None)])
def test_get_cached_gex_returns_dte_split(
    split: tuple[float | None, float | None],
) -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 105.0, 95.0, {}, None, *split)
    data = client.get("/api/v1/cache/gex/AAPL").json()["data"]
    assert (data["net_gex_dte_le2"], data["net_gex_dte_gt2"]) == split
