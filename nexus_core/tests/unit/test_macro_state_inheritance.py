"""大盤體制沿用舊快照、MDD／參數組路由與 detail_label。"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from market_analysis import x_guards as g
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import MddView
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from services import macro_state_service as svc

_INPUTS = "market_analysis.index_microstructure.get_market_regime_inputs"
_MDD = "services.mdd_guard_service.get_effective_mdd_view"
_PROFILE = "services.regime_profile_service.get_guard_profile"


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    svc.reset_last_good()
    yield
    svc.reset_last_good()


def _inputs(spot: float = 99.39, vts: Optional[float] = 0.94) -> MarketRegimeInputs:
    return MarketRegimeInputs(
        regime="NORMAL",
        vix=15.0,
        vts_ratio=vts,
        spy_spot=spot,
        gamma_flip=100.0,
        computed_at=0.0,
    )


def _view(last_dd: Optional[float] = -0.01, state: str = "NORMAL") -> MddView:
    return MddView(
        state=state,
        stored_state=state,
        red_armed=True,
        red_lockout_until=None,
        remaining_trading_days=0,
        last_dd=last_dd,
    )


@contextmanager
def _user_reads(
    view: Any = None,
    profile: Optional[RegimeRiskProfile] = REGIME_PROFILE_CONSERVATIVE,
) -> Iterator[None]:
    mdd = (
        AsyncMock(side_effect=view)
        if isinstance(view, Exception)
        else AsyncMock(return_value=view or _view())
    )
    with (
        patch(_MDD, mdd),
        patch(_PROFILE, AsyncMock(return_value=profile)),
    ):
        yield


async def _state(
    inputs: MarketRegimeInputs, user_id: Optional[int] = 1
) -> g.MacroState:
    with patch(_INPUTS, AsyncMock(return_value=inputs)):
        return await svc.get_shared_macro_state(user_id)


async def _hang() -> None:
    await asyncio.Event().wait()


def _clock(now: float) -> Any:
    # 只替換服務模組看到的時鐘，不影響 asyncio 事件迴圈
    return patch.object(svc, "time", SimpleNamespace(monotonic=lambda: now))


async def _timed_out_after(age: float) -> g.MacroState:
    with _clock(1000.0):
        await _state(_inputs(spot=101.0))
    with patch(_INPUTS, _hang), _clock(1000.0 + age):
        return await svc.get_shared_macro_state(1, timeout_s=0.01)


@pytest.mark.asyncio
async def test_timeout_uses_recent_last_good_with_age() -> None:
    with _user_reads():
        state = await _timed_out_after(185.0)
    assert state.regime == "A"
    assert state.stale_age_seconds == pytest.approx(185.0)
    assert state.detail_label.endswith("（4 分鐘前快照）")
    assert not g.macro_allows_priority(state)


@pytest.mark.asyncio
async def test_timeout_with_expired_last_good_is_unknown() -> None:
    with _user_reads():
        state = await _timed_out_after(601.0)
    assert state == g.UNKNOWN_MACRO
    assert state.detail_label == "未知"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [AsyncMock(return_value=None), AsyncMock(side_effect=RuntimeError("boom"))],
)
async def test_none_or_exception_uses_last_good(failure: AsyncMock) -> None:
    with _user_reads():
        await _state(_inputs())
        with patch(_INPUTS, failure):
            state = await svc.get_shared_macro_state(1)
    assert state.regime == "B"
    assert state.stale_age_seconds is not None


@pytest.mark.asyncio
async def test_b_shallow_conservative_detail_label() -> None:
    with _user_reads():
        state = await _state(_inputs())
    assert state.detail_label == "B 淺負（緩衝 −0.61%｜VTS 0.94）｜保守 MDD ≤ 10.0%"
    assert state.label == "B 淺負（緩衝 −0.61%）"
    assert state.allow_channel4
    assert state.stale_age_seconds is None


@pytest.mark.asyncio
async def test_aggressive_profile_routes_with_its_yellow_line() -> None:
    view = _view(last_dd=-0.09)
    with _user_reads(view):
        conservative = await _state(_inputs())
    with _user_reads(view, REGIME_PROFILE_AGGRESSIVE):
        aggressive = await _state(_inputs())
    assert not conservative.allow_channel4
    assert aggressive.allow_channel4
    assert aggressive.risk_mode == "AGGRESSIVE"
    assert aggressive.detail_label.endswith("｜積極 MDD ≤ 16.0%")


@pytest.mark.asyncio
async def test_macro_state_unlock_switches_flow_independently() -> None:
    with _user_reads():
        state_a = await _state(_inputs(spot=101.2, vts=0.95))
        state_bad_vts = await _state(_inputs(spot=101.2, vts=1.05))
    assert state_a.unlock_aggressive_equity is True
    assert state_a.unlock_full_cc is None
    assert state_a.unlock_status_label == "積極權益：已解鎖／CC 開倉：未評估"
    assert state_bad_vts.unlock_aggressive_equity is False
    assert state_bad_vts.unlock_full_cc is None
    assert state_bad_vts.unlock_status_label == "積極權益：未解鎖／CC 開倉：未評估"


@pytest.mark.asyncio
@pytest.mark.parametrize("view", [RuntimeError("db"), _view(last_dd=None)])
async def test_unknown_mdd_never_allows_new_entries(view: Any) -> None:
    with _user_reads(view):
        state = await _state(_inputs(spot=101.0))
    assert state.regime == "A"
    assert not state.allow_channel1
    assert not state.allow_channel4
    assert state.risk_mode == "CONSERVATIVE"


@pytest.mark.asyncio
async def test_without_user_id_never_allows_new_entries() -> None:
    state = await _state(_inputs(spot=101.0), user_id=None)
    assert state.regime == "A"
    assert not state.allow_channel1
    assert not state.allow_channel4
    assert state.risk_mode is None
    assert state.detail_label == "A（緩衝 +1.00%｜VTS 0.94）"


@pytest.mark.asyncio
async def test_unknown_vts_never_allows_channel4() -> None:
    with _user_reads():
        state = await _state(_inputs(spot=101.0, vts=None))
    assert not state.allow_channel4
    assert "VTS 未知" in state.detail_label


@pytest.mark.asyncio
async def test_profile_read_failure_omits_risk_mode() -> None:
    with _user_reads(profile=None):
        state = await _state(_inputs())
    assert state.risk_mode is None
    assert "MDD" not in state.detail_label


@pytest.mark.parametrize(
    "state, label",
    [
        (g.UNKNOWN_MACRO, "未知"),
        (g.MacroState("A", 1.0, stale_age_seconds=60.0), "A（緩衝 +1.00%）"),
        (
            g.MacroState("B", -1.32, "DEEP", vts_ratio=0.9),
            "B 深負（緩衝 −1.32%）",
        ),
        (g.MacroState("C", None, risk_mode="AGGRESSIVE"), "C"),
    ],
)
def test_label_ignores_new_fields(state: g.MacroState, label: str) -> None:
    assert state.label == label


def test_stale_a_does_not_allow_priority() -> None:
    assert g.macro_allows_priority(g.MacroState("A", 1.0))
    assert not g.macro_allows_priority(g.MacroState("A", 1.0, stale_age_seconds=1.0))
