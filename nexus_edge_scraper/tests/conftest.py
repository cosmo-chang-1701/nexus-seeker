from collections.abc import Iterator

import pytest

import local_api


@pytest.fixture(autouse=True)
def _no_edge_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """既有測試維持 fail-open，即使開發者環境設了 EDGE_API_TOKEN。"""
    monkeypatch.delenv("EDGE_API_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _isolate_reddit_state() -> Iterator[None]:
    """每個測試前後重設 Reddit 快取、冷卻狀態與 single-flight 追蹤，避免測試互相污染。"""
    local_api._reset_reddit_state()
    yield
    local_api._reset_reddit_state()
