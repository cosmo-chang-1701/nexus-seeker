import pytest

import scheduler


@pytest.fixture(autouse=True)
def _no_edge_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """既有測試維持 fail-open，即使開發者環境設了 EDGE_API_TOKEN。"""
    monkeypatch.delenv("EDGE_API_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _no_pin_noise(monkeypatch: pytest.MonkeyPatch) -> None:
    """pin_noise 在週四／週五盤中會打 Yahoo；經 scheduler 的呼叫一律停用。"""

    async def _disabled(symbol: str, spot: float, call_wall: float) -> None:
        return None

    monkeypatch.setattr(scheduler, "maybe_refresh_pin_noise", _disabled)
