import logging
import re
from typing import Any, Iterable, List
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from local_api import app
from local_api.auth import log_auth_mode

client = TestClient(app)

TOKEN = "unit-test-secret-token-0123456789-abcdefXYZ"
SHORT = "short-secret-xyz"
HEALTH = "/api/v1/health/sys"


def test_unset_is_fail_open() -> None:
    assert client.get(HEALTH).status_code == 200


def test_blank_token_behaves_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGE_API_TOKEN", "   ")
    assert client.get(HEALTH).status_code == 200


def test_set_token_enforced(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("EDGE_API_TOKEN", TOKEN)
    missing = client.get(HEALTH)
    wrong = client.get(HEALTH, headers={"X-Edge-Token": "nope-" + TOKEN[:10]})
    ok = client.get(HEALTH, headers={"X-Edge-Token": TOKEN})
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert ok.status_code == 200
    for r in (missing, wrong):
        body = r.json()
        assert set(body) == {"status", "message"}
        assert body["status"] == "unauthorized"
        assert isinstance(body["message"], str) and body["message"]
        assert TOKEN not in r.text
    assert TOKEN not in caplog.text


def test_unauthorized_sync_does_not_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGE_API_TOKEN", TOKEN)
    with patch("database.upsert_tracked_symbols") as mock_upsert:
        r = client.post("/api/v1/watchlist/sync", json={"symbols": ["AAPL"]})
    assert r.status_code == 401
    mock_upsert.assert_not_called()


@pytest.mark.parametrize("path", ["/openapi.json", "/docs", "/redoc"])
def test_docs_routes_disabled(path: str) -> None:
    assert client.get(path).status_code == 404


def _declared_routes(routes: Iterable[Any]) -> List[Any]:
    """收集宣告的路由；新版 FastAPI 的 include_router 包裝需經 original_router 展開。"""
    declared: List[Any] = []
    for r in routes:
        router = getattr(r, "original_router", None)
        if router is None:
            declared.append(r)
        else:
            declared.extend(_declared_routes(router.routes))
    return declared


def test_every_route_has_auth_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    """每個路由操作不帶 token 都必須回 401（以實際請求判定，不依賴框架內部型別）。"""
    monkeypatch.setenv("EDGE_API_TOKEN", TOKEN)
    operations = [
        (method.upper(), path)
        for path, item in app.openapi()["paths"].items()
        for method in item
    ]
    assert len(operations) > 10

    # websocket／mount／隱藏路由不會出現在 schema 裡，會漏驗，一律不允許
    declared = _declared_routes(app.routes)
    assert all(isinstance(r, APIRoute) and r.include_in_schema for r in declared)
    assert sum(len(r.methods) for r in declared) == len(operations)

    for method, path in operations:
        url = re.sub(r"\{[^}]+\}", "AAPL", path)
        assert client.request(method, url).status_code == 401, f"{method} {path}"


def test_log_auth_mode_unset(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        log_auth_mode()
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_log_auth_mode_short(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("EDGE_API_TOKEN", SHORT)
    with caplog.at_level(logging.INFO):
        log_auth_mode()
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert SHORT not in caplog.text


def test_log_auth_mode_strong(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("EDGE_API_TOKEN", TOKEN)
    with caplog.at_level(logging.INFO):
        log_auth_mode()
    assert [r.levelno for r in caplog.records] == [logging.INFO]
    assert TOKEN not in caplog.text
