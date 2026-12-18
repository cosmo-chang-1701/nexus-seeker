"""閘門失敗記錄器：範圍語意、閘門各失敗路徑的記錄，以及 edge_get_yahoo 的記錄點。

記錄為純觀測：例外型別與訊息必須與未記錄時完全相同。全程離線。
"""

import asyncio
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from services import rate_gate
from services.market_data_service import _core
from services.rate_gate import (
    GateFailureRecorder,
    GatePolicy,
    RateGate,
    RateGateCooldownError,
    RateGateQueueFullError,
    RateGateTimeoutError,
    mark_interactive_request,
    note_gate_failure,
    record_gate_failures,
)


@pytest.fixture(autouse=True)
def _clean_gates() -> Iterator[None]:
    rate_gate.reset_for_tests()
    yield
    rate_gate.reset_for_tests()


def _policy(**kw: Any) -> GatePolicy:
    base: dict[str, Any] = dict(
        name="t",
        window_limit=100,
        window_seconds=60.0,
        max_concurrency=1,
        max_wait_interactive=0.05,
        max_wait_background=0.05,
    )
    base.update(kw)
    return GatePolicy(**base)


async def _settle(n: int = 5) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# 範圍語意
# ---------------------------------------------------------------------------
def test_note_outside_scope_is_noop() -> None:
    note_gate_failure("yahoo", "busy")
    with record_gate_failures() as rec:
        pass
    assert not rec
    assert rec.kinds() == set()
    assert rec.primary_kind() is None


def test_nested_scopes_both_receive() -> None:
    with record_gate_failures() as outer:
        with record_gate_failures() as inner:
            note_gate_failure("yahoo", "timeout")
        note_gate_failure("sec", "cooldown")
    assert inner.kinds() == {"timeout"}
    assert outer.kinds() == {"timeout", "cooldown"}
    assert outer.kinds("sec") == {"cooldown"}
    assert bool(outer)


async def test_child_task_writes_to_parent_scope() -> None:
    with record_gate_failures() as rec:
        await asyncio.create_task(_note("yahoo", "queue_full"))
    assert rec.kinds("yahoo") == {"queue_full"}


async def _note(source: str, kind: Any) -> None:
    note_gate_failure(source, kind)


async def test_sibling_tasks_do_not_pollute_each_other() -> None:
    async def scoped(kind: Any) -> GateFailureRecorder:
        with record_gate_failures() as rec:
            await _settle()
            note_gate_failure("yahoo", kind)
            await _settle()
        return rec

    a, b = await asyncio.gather(scoped("timeout"), scoped("busy"))
    assert a.kinds() == {"timeout"}
    assert b.kinds() == {"busy"}


def test_primary_kind_priority() -> None:
    rec = GateFailureRecorder()
    rec.add("yahoo", "busy")
    assert rec.primary_kind() == "busy"
    rec.add("yahoo", "timeout")
    assert rec.primary_kind() == "timeout"
    rec.add("sec", "queue_full")
    assert rec.primary_kind() == "queue_full"
    assert rec.primary_kind("yahoo") == "timeout"
    rec.add("fred", "cooldown")
    assert rec.primary_kind() == "cooldown"
    assert rec.primary_kind("yahoo") == "timeout"


def test_many_events_do_not_drop_later_kinds() -> None:
    rec = GateFailureRecorder()
    for _ in range(100):
        rec.add("yahoo", "timeout")
    rec.add("yahoo", "cooldown")
    assert len(rec.events) == 2
    assert rec.primary_kind() == "cooldown"


# ---------------------------------------------------------------------------
# RateGate 各失敗路徑
# ---------------------------------------------------------------------------
async def test_gate_timeout_recorded_and_reraised() -> None:
    gate = RateGate(_policy())
    holder = await gate.acquire()
    with record_gate_failures() as rec:
        with pytest.raises(RateGateTimeoutError) as ei:
            await gate.acquire()
    gate.release(holder)
    assert rec.events == {("t", "timeout"): None}
    assert str(ei.value) == "t 排隊逾時（background，等待 0 秒仍未核發）"


async def test_gate_queue_full_recorded_and_reraised() -> None:
    gate = RateGate(_policy(max_queue_depth_background=1, max_wait_background=5.0))
    holder = await gate.acquire()
    waiter = asyncio.create_task(gate.acquire())
    await _settle()
    with record_gate_failures() as rec:
        with pytest.raises(RateGateQueueFullError) as ei:
            await gate.acquire()
    assert rec.events == {("t", "queue_full"): None}
    assert str(ei.value) == "t 佇列已滿（background，上限 1）"
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    gate.release(holder)


async def test_gate_cooldown_fast_fail_recorded() -> None:
    gate = RateGate(_policy())
    gate.trip(30.0)
    with record_gate_failures() as rec:
        with pytest.raises(RateGateCooldownError) as ei:
            await gate.acquire()
    assert rec.events == {("t", "cooldown"): None}
    assert str(ei.value) == "T rate limited, fast-circuit to fallback"


async def test_gate_queued_waiter_tripped_recorded() -> None:
    gate = RateGate(_policy(max_wait_background=5.0))
    holder = await gate.acquire()

    async def waiter() -> None:
        with record_gate_failures() as rec:
            with pytest.raises(RateGateCooldownError):
                await gate.acquire()
        assert rec.events == {("t", "cooldown"): None}

    task = asyncio.create_task(waiter())
    await _settle()
    gate.trip(30.0)
    await task
    gate.release(holder)


async def test_gate_cancel_not_recorded() -> None:
    gate = RateGate(_policy(max_wait_background=5.0))
    holder = await gate.acquire()
    with record_gate_failures() as rec:
        task = asyncio.create_task(gate.acquire())
        await _settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    gate.release(holder)
    assert not rec


async def test_gate_success_not_recorded() -> None:
    gate = RateGate(_policy())
    with record_gate_failures() as rec:
        with mark_interactive_request():
            ticket = await gate.acquire()
        gate.release(ticket)
    assert not rec


# ---------------------------------------------------------------------------
# edge_get_yahoo 記錄點
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code = status
        self.headers: dict[str, str] = {}
        self._body = body

    def json(self) -> Any:
        return self._body


class _Client:
    def __init__(self, resp: Any = None, exc: Exception | None = None) -> None:
        self._resp = resp
        self._exc = exc

    async def get(self, url: str) -> Any:
        if self._exc is not None:
            raise self._exc
        return self._resp


async def test_edge_503_recorded_as_busy() -> None:
    with record_gate_failures() as rec:
        with pytest.raises(_core.YahooEdgeBusyError):
            await _core.edge_get_yahoo(_Client(_Resp(503)), "u", "edge_options")
    assert rec.kinds("yahoo") == {"busy"}


async def test_edge_status_busy_recorded_as_busy() -> None:
    with record_gate_failures() as rec:
        with pytest.raises(_core.YahooEdgeBusyError):
            await _core.edge_get_yahoo(
                _Client(_Resp(200, {"status": "busy"})), "u", "edge_options"
            )
    assert rec.kinds("yahoo") == {"busy"}


async def test_edge_timeout_recorded_as_busy() -> None:
    with record_gate_failures() as rec:
        with pytest.raises(_core.YahooEdgeBusyError):
            await _core.edge_get_yahoo(
                _Client(exc=httpx.ReadTimeout("t")), "u", "edge_history"
            )
    assert rec.kinds("yahoo") == {"busy"}


async def test_edge_429_recorded_as_cooldown() -> None:
    with record_gate_failures() as rec:
        with pytest.raises(_core.YahooRateLimitedError):
            await _core.edge_get_yahoo(_Client(_Resp(429)), "u", "edge_options")
    assert rec.kinds("yahoo") == {"cooldown"}


async def test_edge_status_rate_limited_recorded_as_cooldown() -> None:
    with record_gate_failures() as rec:
        with pytest.raises(_core.YahooRateLimitedError):
            await _core.edge_get_yahoo(
                _Client(_Resp(200, {"status": "rate_limited"})), "u", "edge_options"
            )
    assert rec.kinds("yahoo") == {"cooldown"}


async def test_edge_cooldown_fast_path_recorded() -> None:
    rate_gate.get_gate("yahoo").trip(30.0)
    with record_gate_failures() as rec:
        with pytest.raises(_core.YahooRateLimitedError):
            await _core.edge_get_yahoo(_Client(_Resp(200)), "u", "edge_options")
    assert rec.events == {("yahoo", "cooldown"): None}
