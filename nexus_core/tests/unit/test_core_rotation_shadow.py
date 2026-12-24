"""單元測試：推播引擎的核心輪動影子紀錄階段（只寫紀錄，不推播）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import patch

import config
from cogs.trading import push_engine_dry_run as mod
from market_analysis.regime_allocation import (
    AllocationTarget,
    RotationOrder,
    RotationPlan,
)
from services.core_rotation_service import CoreRotationDecision

from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_C,
    M,
    WED,
    Harness,
    at,
    h,  # noqa: F401  （fixture）
    stock_row,
)


def _ready() -> CoreRotationDecision:
    target = AllocationTarget(True, 0.3, 0.05, False, True, False, ())
    plan = RotationPlan(
        True, (RotationOrder("SPY", "SELL", 7),), (("QQQ", 100),), ("原因",)
    )
    return CoreRotationDecision("READY", "C", target, "C|CORE|30", plan, ("原因",))


def _shadow_rows(h: Harness) -> list[dict[str, Any]]:  # noqa: F811
    return h.log_entries(mod.EVENT_ROTATION_SHADOW)


def _evaluated(h: Harness) -> list[int]:  # noqa: F811
    return [c.args[1] for c in h.mocks["decide"].await_args_list]


async def test_ready_decision_only_records(
    h: Harness,  # noqa: F811
    caplog: Any,
) -> None:
    h.mocks["decide"].return_value = _ready()
    cog = h.new_cog()
    with caplog.at_level(logging.INFO, logger=mod.__name__):
        await cog.run_tick(at(WED, 10, 2))

    h.mocks["notify"].assert_not_called()
    h.mocks["claim"].assert_not_called()
    h.mocks["set_cooldown"].assert_not_called()
    (row,) = _shadow_rows(h)
    assert row["verdict"] == mod.VERDICT_INFO
    assert row["user_id"] == 1
    assert row["payload"] == {
        "status": "READY",
        "regime": "C",
        "target_key": "C|CORE|30",
        "boxx_floor": 0.3,
        "orders": [{"symbol": "SPY", "side": "SELL", "shares": 7}],
        "cc_blocked": [{"symbol": "QQQ", "shares": 100}],
        "quote_age_seconds": {"BOXX": None, "SPY": None, "QQQ": None},
    }
    lines = [r.getMessage() for r in caplog.records if "輪動影子紀錄" in r.getMessage()]
    assert lines == [
        "[PushEngineDryRun] 輪動影子紀錄 uid=1 status=READY target=C|CORE|30"
    ]
    assert mod.EVENT_ROTATION_SHADOW not in mod._CONTROL_EVENT_KINDS


async def test_notify_calls_identical_whatever_shadow_does(
    h: Harness,  # noqa: F811
) -> None:
    async def _hang(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(30)

    async def _run(side_effect: Any) -> list[Any]:
        h.db_rows.clear()
        h.mocks["notify"].reset_mock()
        h.mocks["decide"].side_effect = side_effect
        h.mocks["decide"].return_value = _ready()
        await h.new_cog().run_tick(at(WED, 10, 2))
        # 物件位址每輪不同，以內容比對
        return [
            (
                c.args[1:],
                {k: (v.to_dict() if k == "embed" else v) for k, v in c.kwargs.items()},
            )
            for c in h.mocks["notify"].call_args_list
        ]

    # 體制 C 轉入會送出 P0 卡，作為比對基準
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("NVDA", 10.0)]
    baseline = await _run(None)
    assert baseline
    assert await _run(RuntimeError("boom")) == baseline
    with patch(f"{M}.SHADOW_USER_TIMEOUT_SECONDS", 0.5):
        assert await _run(_hang) == baseline
    with patch(f"{M}.SHADOW_TOTAL_TIMEOUT_SECONDS", 0.5):
        assert await _run(_hang) == baseline


async def test_evaluates_once_per_window_and_never_outside(
    h: Harness,  # noqa: F811
) -> None:
    h.user_ids = [1, 2]
    cog = h.new_cog()
    for hour, minute in ((9, 57), (10, 22), (14, 0)):
        await cog.run_tick(at(WED, hour, minute))
    assert _evaluated(h) == []

    for minute in (2, 7, 12, 17):
        await cog.run_tick(at(WED, 10, minute))
    assert _evaluated(h) == [1, 2]
    assert h.mocks["rotation_market"].await_count == 1
    kwargs = h.mocks["rotation_market"].await_args.kwargs
    assert kwargs["live_regime"] == "A"
    assert kwargs["spx_buffer_pct"] is not None


async def test_one_user_failure_does_not_stop_others(
    h: Harness,  # noqa: F811
    caplog: Any,
) -> None:
    async def _decide(bot: Any, user_id: int, **kwargs: Any) -> CoreRotationDecision:
        if user_id == 1:
            raise RuntimeError("機密 12345")
        return _ready()

    h.user_ids = [1, 2]
    h.mocks["decide"].side_effect = _decide
    await h.new_cog().run_tick(at(WED, 10, 2))
    assert [r["user_id"] for r in _shadow_rows(h)] == [2]
    assert "12345" not in caplog.text


async def test_user_timeout_does_not_block_next_user(
    h: Harness,  # noqa: F811
    caplog: Any,
) -> None:
    async def _decide(bot: Any, user_id: int, **kwargs: Any) -> CoreRotationDecision:
        if user_id == 1:
            await asyncio.sleep(30)
        return _ready()

    h.user_ids = [1, 2]
    h.mocks["decide"].side_effect = _decide
    with patch(f"{M}.SHADOW_USER_TIMEOUT_SECONDS", 0.5):
        await h.new_cog().run_tick(at(WED, 10, 2))
    assert _evaluated(h) == [1, 2]
    assert [r["user_id"] for r in _shadow_rows(h)] == [2]
    assert "使用者 1 輪動影子紀錄失敗: TimeoutError" in caplog.text


async def test_shadow_phase_runs_last(h: Harness) -> None:  # noqa: F811
    order: list[str] = []
    cog = h.new_cog()
    names = [n for n in dir(cog) if n.startswith("_phase_")]
    assert "_phase_rotation_shadow" in names

    def _spy(name: str) -> Any:
        async def _run(tick: Any) -> None:
            order.append(name)

        return _run

    for name in names:
        setattr(cog, name, _spy(name))
    await cog.run_tick(at(WED, 10, 2))
    assert order[-1] == "_phase_rotation_shadow"
    assert order.count("_phase_rotation_shadow") == 1


async def test_log_disabled_fetches_no_quotes(
    h: Harness,  # noqa: F811
) -> None:
    h.mocks["decide"].return_value = _ready()
    cog = h.new_cog()
    # 直接跑影子階段：其他階段（BOXX 歸集）本就會抓報價
    tick = mod._Tick(
        now_et=at(WED, 10, 2),
        trade_date=WED,
        session=await cog._load_session(WED),  # type: ignore[arg-type]
    )
    with patch.object(config, "PUSH_ENGINE_DRY_RUN_LOG_ENABLED", False):
        await cog._phase_rotation_shadow(tick)
    assert _evaluated(h) == [1]
    h.mocks["quote"].assert_not_called()


async def test_total_timeout_without_pending_users_logs_differently(
    h: Harness,  # noqa: F811
    caplog: Any,
) -> None:
    async def _hang(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(30)

    cog = h.new_cog()
    with (
        patch(f"{M}.SHADOW_TOTAL_TIMEOUT_SECONDS", 0.5),
        patch.object(cog, "_all_user_ids", side_effect=_hang),
    ):
        tick = mod._Tick(
            now_et=at(WED, 10, 2),
            trade_date=WED,
            session=await cog._load_session(WED),  # type: ignore[arg-type]
        )
        await cog._phase_rotation_shadow(tick)
    assert "無未評估使用者可列出" in caplog.text
    assert "未評估的使用者:" not in caplog.text


async def test_total_timeout_logs_unreached_users_and_marks_node(
    h: Harness,  # noqa: F811
    caplog: Any,
) -> None:
    async def _hang(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(30)

    h.user_ids = [1, 2]
    h.mocks["decide"].side_effect = _hang
    cog = h.new_cog()
    with patch(f"{M}.SHADOW_TOTAL_TIMEOUT_SECONDS", 0.5):
        await cog.run_tick(at(WED, 10, 2))
        await cog.run_tick(at(WED, 10, 7))
    assert "未評估的使用者: [1, 2]" in caplog.text
    assert _evaluated(h) == [1]


async def test_unavailable_user_list_does_not_mark_node(
    h: Harness,  # noqa: F811
) -> None:
    cog = h.new_cog()
    h.user_ids = []
    await cog.run_tick(at(WED, 10, 2))
    assert _evaluated(h) == []
    h.user_ids = [1]
    await cog.run_tick(at(WED, 10, 7))
    assert _evaluated(h) == [1]


async def test_intraday_c_recorded_once(h: Harness) -> None:  # noqa: F811
    cog = h.new_cog()
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 0))
    await cog.run_tick(at(WED, 11, 5))
    h.inputs = INPUTS_A
    await cog.run_tick(at(WED, 14, 0))
    h.mocks["save_c"].assert_awaited_once_with(WED)


async def test_c_outside_regular_hours_not_recorded(
    h: Harness,  # noqa: F811
) -> None:
    h.inputs = INPUTS_C
    cog = h.new_cog()
    await cog.run_tick(at(WED, 9, 0))
    await cog.run_tick(at(WED, 16, 20))
    h.mocks["save_c"].assert_not_called()


async def test_failed_c_write_retries_next_tick(h: Harness) -> None:  # noqa: F811
    h.inputs = INPUTS_C
    h.mocks["save_c"].side_effect = [RuntimeError("db"), None, None]
    cog = h.new_cog()
    for minute in (0, 5, 10):
        await cog.run_tick(at(WED, 11, minute))
    assert h.mocks["save_c"].await_count == 2
