from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.event_monitor import EventMonitor


def _leader_bot() -> MagicMock:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    bot._is_leader_instance = True
    return bot


@pytest.mark.asyncio
async def test_send_event_alert_uses_embed_builder() -> None:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    monitor = EventMonitor(bot)
    embed = object()
    events = [SimpleNamespace(type="ECONOMIC", event="CPI", tte_hours=8)]

    with (
        patch(
            "services.event_monitor.get_full_user_context",
            return_value=SimpleNamespace(
                capital=100000.0,
                risk_limit=15.0,
                total_weighted_delta=20.0,
                total_theta=0.2,
                total_gamma=-5.0,
                total_vanna=6.0,
            ),
        ),
        patch(
            "services.event_monitor.get_quote",
            new=AsyncMock(return_value={"c": 500.0}),
        ),
        patch(
            "services.event_monitor.create_proactive_event_alert_embed",
            return_value=[embed],
        ) as mock_create,
    ):
        await monitor._send_event_alert(123, events)

    payloads = mock_create.call_args.args[0]
    assert len(payloads) == 1
    assert payloads[0]["name"] == "🔴 經濟數據: CPI"
    assert "持倉風險狀態" not in payloads[0]["risk_status"]
    assert "Vanna" in payloads[0]["instruction"] or "賣方" in payloads[0]["instruction"]
    bot.queue_dm.assert_awaited_once_with(123, embed=embed)


class _Kv:
    def __init__(self) -> None:
        self.store: dict[str, int] = {}

    def get(self, key: str) -> int | None:
        return self.store.get(key)


kv = _Kv()


async def _save(key: str, value: int) -> bool:
    kv.store[key] = value
    return True


@pytest.fixture(autouse=True)
def _reset_kv() -> None:
    kv.store.clear()


@pytest.mark.asyncio
async def test_check_upcoming_events_deduplicates_alerts() -> None:
    bot = _leader_bot()
    monitor = EventMonitor(bot)
    event = SimpleNamespace(
        type="ECONOMIC",
        event="CPI",
        time="2026-05-21T20:30:00",
        tte_hours=6,
    )

    with (
        patch("services.event_monitor.get_all_user_ids", return_value=[123]),
        patch("services.event_monitor.get_kv_cache_or_raise", side_effect=kv.get),
        patch("database.save_kv_cache", new=_save),
        patch(
            "services.event_monitor.calendar_service.get_portfolio_events",
            new=AsyncMock(return_value=[event]),
        ),
        patch.object(monitor, "_send_event_alert", new_callable=AsyncMock) as mock_send,
    ):
        await monitor.check_upcoming_events()
        await monitor.check_upcoming_events()

    mock_send.assert_awaited_once_with(123, [event])


@pytest.mark.asyncio
async def test_muted_events_are_not_marked_and_arrive_after_unmute() -> None:
    """過去先把事件標記為已提醒、到 _send_event_alert 才查開關，靜音期間的事件永久遺失。"""
    bot = _leader_bot()
    monitor = EventMonitor(bot)
    event = SimpleNamespace(
        type="EARNINGS", symbol="NVDA", date="2026-05-21", tte_hours=20
    )

    enabled = {"on": False}
    with (
        patch("services.event_monitor.get_all_user_ids", return_value=[123]),
        patch("services.event_monitor.get_kv_cache_or_raise", side_effect=kv.get),
        patch("database.save_kv_cache", new=_save),
        patch(
            "services.event_monitor.calendar_service.get_portfolio_events",
            new=AsyncMock(return_value=[event]),
        ),
        patch(
            "database.is_notification_enabled",
            side_effect=lambda uid, key: enabled["on"],
        ),
        patch.object(
            monitor, "_send_event_alert", new=AsyncMock(return_value=True)
        ) as mock_send,
    ):
        await monitor.check_upcoming_events()
        mock_send.assert_not_awaited()

        enabled["on"] = True
        await monitor.check_upcoming_events()
        mock_send.assert_awaited_once_with(123, [event])


@pytest.mark.asyncio
async def test_failed_send_is_not_marked() -> None:
    bot = _leader_bot()
    monitor = EventMonitor(bot)
    event = SimpleNamespace(type="ECONOMIC", event="CPI", time="t", tte_hours=6)

    with (
        patch("services.event_monitor.get_all_user_ids", return_value=[123]),
        patch("services.event_monitor.get_kv_cache_or_raise", side_effect=kv.get),
        patch("database.save_kv_cache", new=_save),
        patch(
            "services.event_monitor.calendar_service.get_portfolio_events",
            new=AsyncMock(return_value=[event]),
        ),
        patch.object(
            monitor, "_send_event_alert", new=AsyncMock(return_value=False)
        ) as mock_send,
    ):
        await monitor.check_upcoming_events()
        await monitor.check_upcoming_events()

    assert mock_send.await_count == 2


@pytest.mark.asyncio
async def test_restart_new_instance_does_not_resend() -> None:
    event = SimpleNamespace(type="ECONOMIC", event="CPI", time="t", tte_hours=6)
    with (
        patch("services.event_monitor.get_all_user_ids", return_value=[123]),
        patch(
            "services.event_monitor.calendar_service.get_portfolio_events",
            new=AsyncMock(return_value=[event]),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("services.event_monitor.get_kv_cache_or_raise", side_effect=kv.get),
        patch("database.save_kv_cache", new=_save),
        patch.object(
            EventMonitor, "_send_event_alert", new=AsyncMock(return_value=True)
        ) as mock_send,
    ):
        await EventMonitor(_leader_bot()).check_upcoming_events()
        await EventMonitor(_leader_bot()).check_upcoming_events()

    mock_send.assert_awaited_once()
    assert "event_cal_alert_123_ECONOMIC_CPI_t" in kv.store


@pytest.mark.asyncio
async def test_follower_does_nothing() -> None:
    bot = MagicMock()
    bot._is_leader_instance = False
    monitor = EventMonitor(bot)
    with (
        patch("services.event_monitor.get_all_user_ids") as users,
        patch.object(monitor, "_send_event_alert", new=AsyncMock()) as mock_send,
    ):
        assert await monitor.check_upcoming_events() is False

    users.assert_not_called()
    mock_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_kv_read_failure_skips_event() -> None:
    event = SimpleNamespace(type="ECONOMIC", event="CPI", time="t", tte_hours=6)
    monitor = EventMonitor(_leader_bot())
    with (
        patch("services.event_monitor.get_all_user_ids", return_value=[123]),
        patch(
            "services.event_monitor.calendar_service.get_portfolio_events",
            new=AsyncMock(return_value=[event]),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.cache.get_read_connection", side_effect=RuntimeError("down")),
        patch("database.save_kv_cache", new=AsyncMock()) as mock_save,
        patch.object(monitor, "_send_event_alert", new=AsyncMock()) as mock_send,
    ):
        await monitor.check_upcoming_events()

    mock_send.assert_not_awaited()
    mock_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_calendar_cog_retries_until_leader() -> None:
    """部署後 4 小時迴圈早於 leader 選舉：非 leader 時要短間隔重試，成為 leader 後補跑。"""
    import asyncio

    from cogs.calendar import CalendarCog

    cog = CalendarCog.__new__(CalendarCog)
    cog._leader_retry_task = None
    cog._LEADER_RETRY_SECONDS = 0.01
    results = [False, False, True]
    cog.monitor = MagicMock()
    cog.monitor.check_upcoming_events = AsyncMock(side_effect=results)

    await cog._run_event_alert_check()
    assert cog._leader_retry_task is not None
    await asyncio.wait_for(cog._leader_retry_task, timeout=2)

    assert cog.monitor.check_upcoming_events.await_count == 3


@pytest.mark.asyncio
async def test_calendar_cog_cancels_pending_retry_on_rerun_and_unload() -> None:
    import asyncio

    from cogs.calendar import CalendarCog

    cog = CalendarCog.__new__(CalendarCog)
    cog._leader_retry_task = None
    cog._LEADER_RETRY_SECONDS = 3600.0
    cog.monitor = MagicMock()
    cog.monitor.check_upcoming_events = AsyncMock(return_value=False)
    cog.event_checker = MagicMock()

    await cog._run_event_alert_check()
    first = cog._leader_retry_task
    assert first is not None and not first.done()

    await cog._run_event_alert_check()
    await asyncio.sleep(0)
    assert first.cancelled()
    second = cog._leader_retry_task
    assert second is not None and second is not first and not second.done()

    cog.cog_unload()
    await asyncio.sleep(0)
    assert second.cancelled()
    assert cog._leader_retry_task is None


@pytest.mark.asyncio
async def test_calendar_cog_retry_continues_after_exception() -> None:
    import asyncio

    from cogs.calendar import CalendarCog

    cog = CalendarCog.__new__(CalendarCog)
    cog._leader_retry_task = None
    cog._LEADER_RETRY_SECONDS = 0.01
    cog.monitor = MagicMock()
    cog.monitor.check_upcoming_events = AsyncMock(
        side_effect=[False, RuntimeError("boom"), True]
    )

    await cog._run_event_alert_check()
    assert cog._leader_retry_task is not None
    await asyncio.wait_for(cog._leader_retry_task, timeout=2)

    assert cog.monitor.check_upcoming_events.await_count == 3


@pytest.mark.asyncio
async def test_calendar_event_checker_swallows_check_exception() -> None:
    """tasks.loop 遇未處理例外會永久停止，迴圈本體不得往外拋。"""
    from cogs.calendar import CalendarCog

    cog = CalendarCog.__new__(CalendarCog)
    cog._leader_retry_task = None
    cog.monitor = MagicMock()
    cog.monitor.check_upcoming_events = AsyncMock(side_effect=RuntimeError("boom"))

    with (
        patch(
            "cogs.calendar.calendar_service.update_fedwatch_probability",
            new=AsyncMock(),
        ),
        patch(
            "cogs.calendar.calendar_service.update_cpi_deviation",
            new=AsyncMock(),
        ),
    ):
        await CalendarCog.event_checker.coro(cog)

    cog.monitor.check_upcoming_events.assert_awaited_once()
