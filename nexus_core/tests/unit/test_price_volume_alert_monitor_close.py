"""價量警報監控器：23/5 全時段放行閘門、收盤後 16:02 評估與跨午夜去重測試。"""

from datetime import datetime, tzinfo
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import database
import market_time
from cogs.trading.price_volume_alert_monitor import PriceVolumeAlertMonitorCog
from database.price_volume_watch import WatchDirection, upsert_watch
from market_analysis.price_volume_alert import Confirmed15mBar


def _et(y: int, mo: int, d: int, h: int, mi: int) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=market_time.ny_tz)


def _frozen(fake_now: datetime) -> type[datetime]:
    class _Fixed(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return fake_now.astimezone(tz) if tz is not None else fake_now

    return _Fixed


def _bar(bar_time: datetime) -> Confirmed15mBar:
    return Confirmed15mBar(
        symbol="AAPL",
        bar_time=bar_time,
        close=110.0,
        volume=3000.0,
        avg_volume=1000.0,
    )


@pytest.fixture
def mock_bot() -> Any:
    bot = MagicMock()
    bot._is_leader_instance = True
    bot.queue_dm = AsyncMock()
    bot.wait_until_ready = AsyncMock()
    return bot


async def _run_loop_body(cog: Any, now: datetime) -> AsyncMock:
    """以凍結時間跑一次排程主體，回傳被 patch 的 `_evaluate_price_volume_alerts`。"""
    evaluate = AsyncMock()
    with (
        patch("market_time.datetime", _frozen(now)),
        patch.object(cog, "_evaluate_price_volume_alerts", new=evaluate),
        patch(
            "cogs.trading.price_volume_alert_monitor.flush_dispatch_records",
            new=AsyncMock(),
        ),
    ):
        await cog.price_volume_alert_monitor.coro(cog)
    return evaluate


async def test_post_close_1602_evaluates_closing_bar(
    mock_bot: Any, db_conn: Any
) -> None:
    uid = 777901
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)
    now = _et(2026, 11, 11, 16, 2)
    cog = PriceVolumeAlertMonitorCog(mock_bot)

    # 排程主體在收盤後 2 分鐘放行
    assert (await _run_loop_body(cog, now)).await_count == 1

    # 且 15:45 收盤棒（今日）會被評估並告警
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=_bar(datetime(2026, 11, 11, 15, 45))),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now),
    ):
        await cog._evaluate_price_volume_alerts()
    mock_bot.queue_dm.assert_called_once()
    await cog.cog_unload()


async def test_23x5_loop_body_session_gates(mock_bot: Any) -> None:
    cog = PriceVolumeAlertMonitorCog(mock_bot)

    # 盤後 16:17 ET 與盤前 04:17 ET 以延長模式執行
    eval_ah = await _run_loop_body(cog, _et(2026, 11, 11, 16, 17))
    eval_ah.assert_awaited_once_with(include_extended=True)

    eval_pre = await _run_loop_body(cog, _et(2026, 11, 12, 4, 17))
    eval_pre.assert_awaited_once_with(include_extended=True)

    # 週日 20:17 ET（週一為交易日）以延長模式執行
    eval_sun_open = await _run_loop_body(cog, _et(2026, 11, 15, 20, 17))
    eval_sun_open.assert_awaited_once_with(include_extended=True)

    # 常規盤 10:32 ET、正常收盤後 16:02 ET、半日市收盤後 13:02 ET 維持常規模式
    eval_rth = await _run_loop_body(cog, _et(2026, 11, 11, 10, 32))
    eval_rth.assert_awaited_once_with(include_extended=False)

    eval_close = await _run_loop_body(cog, _et(2026, 11, 11, 16, 2))
    eval_close.assert_awaited_once_with(include_extended=False)

    eval_half_close = await _run_loop_body(cog, _et(2026, 11, 27, 13, 2))
    eval_half_close.assert_awaited_once_with(include_extended=False)

    # 03:17 ET（維護）、週五 20:17 ET（週末休市）、週六 16:02 ET、週日 19:47 ET 皆略過
    assert (await _run_loop_body(cog, _et(2026, 11, 12, 3, 17))).await_count == 0
    assert (await _run_loop_body(cog, _et(2026, 11, 13, 20, 17))).await_count == 0
    assert (await _run_loop_body(cog, _et(2026, 11, 14, 16, 2))).await_count == 0
    assert (await _run_loop_body(cog, _et(2026, 11, 15, 19, 47))).await_count == 0

    await cog.cog_unload()


async def test_previous_session_bar_no_alert_at_0932(
    mock_bot: Any, db_conn: Any
) -> None:
    uid = 777902
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)
    now = _et(2026, 11, 11, 9, 32)
    cog = PriceVolumeAlertMonitorCog(mock_bot)
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=_bar(datetime(2026, 11, 10, 15, 45))),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now),
    ):
        await cog._evaluate_price_volume_alerts()
    mock_bot.queue_dm.assert_not_called()
    await cog.cog_unload()


async def test_after_close_row_not_treated_as_closing_bar(
    mock_bot: Any, db_conn: Any
) -> None:
    uid = 777903
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)
    now = _et(2026, 11, 11, 16, 2)
    cog = PriceVolumeAlertMonitorCog(mock_bot)
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=_bar(datetime(2026, 11, 11, 16, 0))),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now),
    ):
        await cog._evaluate_price_volume_alerts()
    mock_bot.queue_dm.assert_not_called()

    # 半日市：13:00 之後起始的列同樣不算收盤棒，12:45 才是
    now2 = _et(2026, 11, 27, 13, 2)
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=_bar(datetime(2026, 11, 27, 13, 0))),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now2),
    ):
        await cog._evaluate_price_volume_alerts()
    mock_bot.queue_dm.assert_not_called()
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=_bar(datetime(2026, 11, 27, 12, 45))),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now2),
    ):
        await cog._evaluate_price_volume_alerts()
    mock_bot.queue_dm.assert_called_once()
    await cog.cog_unload()


async def test_extended_sunday_2017_overnight_triggers_and_dedups_across_midnight(
    mock_bot: Any, db_conn: Any
) -> None:
    """週日 20:17 ET 夜盤觸發後，去重鍵歸屬於週一交易日，跨午夜及週一常規盤不重複發送。"""
    uid = 777904
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)
    cog = PriceVolumeAlertMonitorCog(mock_bot)

    sun_2017 = _et(2026, 11, 15, 20, 17)
    sun_bar = _bar(datetime(2026, 11, 15, 20, 0))
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=sun_bar),
        ) as mock_get_bar,
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=sun_2017),
    ):
        await cog._evaluate_price_volume_alerts(include_extended=True)
    mock_get_bar.assert_awaited_once_with("AAPL", include_extended=True)
    mock_bot.queue_dm.assert_called_once()
    assert database.get_kv_cache(f"price_volume_alert_{uid}_AAPL_20261116")

    # 跨午夜後 00:17 ET 讀到 23:45 棒：同一 23/5 交易日 20261116，不得重複發送
    mock_bot.queue_dm.reset_mock()
    mon_0017 = _et(2026, 11, 16, 0, 17)
    late_bar = _bar(datetime(2026, 11, 15, 23, 45))
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=late_bar),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=mon_0017),
    ):
        await cog._evaluate_price_volume_alerts(include_extended=True)
    mock_bot.queue_dm.assert_not_called()

    # 週一常規盤 10:17 ET 讀到 10:00 棒：同樣歸屬 20261116，不重複發送
    mon_1017 = _et(2026, 11, 16, 10, 17)
    rth_bar = _bar(datetime(2026, 11, 16, 10, 0))
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=rth_bar),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=mon_1017),
    ):
        await cog._evaluate_price_volume_alerts(include_extended=False)
    mock_bot.queue_dm.assert_not_called()
    await cog.cog_unload()


async def test_extended_midnight_crossing_bar_2345_evaluated_at_0017(
    mock_bot: Any, db_conn: Any
) -> None:
    """週一 00:17 ET 應能評估週日 23:45 的跨午夜夜盤 K 棒並以隔日交易日去重。"""
    uid = 777905
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)
    cog = PriceVolumeAlertMonitorCog(mock_bot)

    mon_0017 = _et(2026, 11, 16, 0, 17)
    late_bar = _bar(datetime(2026, 11, 15, 23, 45))
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=late_bar),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=mon_0017),
    ):
        await cog._evaluate_price_volume_alerts(include_extended=True)
    mock_bot.queue_dm.assert_called_once()
    assert database.get_kv_cache(f"price_volume_alert_{uid}_AAPL_20261116")
    await cog.cog_unload()


async def test_extended_rejects_stale_or_prior_session_bars(
    mock_bot: Any, db_conn: Any
) -> None:
    """延長時段必須拒收超過 45 分鐘的陳舊棒、未滿 15 分鐘棒與前一場次棒。"""
    uid = 777906
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)
    cog = PriceVolumeAlertMonitorCog(mock_bot)
    now = _et(2026, 11, 15, 21, 17)

    for bad_time in (
        datetime(2026, 11, 15, 20, 0),  # 77 分鐘前（過期）
        datetime(2026, 11, 15, 21, 5),  # 12 分鐘前（未滿 15 分鐘）
        datetime(2026, 11, 13, 19, 45),  # 前一場次（週五盤後）
    ):
        with (
            patch(
                "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
                new=AsyncMock(return_value=_bar(bad_time)),
            ),
            patch("database.is_notification_enabled", return_value=True),
            patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now),
        ):
            await cog._evaluate_price_volume_alerts(include_extended=True)
        mock_bot.queue_dm.assert_not_called()

    # 32 分鐘前的當場次 K 棒應正常觸發
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=_bar(datetime(2026, 11, 15, 20, 45))),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now),
    ):
        await cog._evaluate_price_volume_alerts(include_extended=True)
    mock_bot.queue_dm.assert_called_once()
    await cog.cog_unload()


async def test_extended_pure_price_zero_volume_multiplier_triggers(
    mock_bot: Any, db_conn: Any
) -> None:
    """延長時段純價格警報（volume_multiplier=0）即使成交量為 0 仍應觸發。"""
    uid = 777907
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 0.0)
    cog = PriceVolumeAlertMonitorCog(mock_bot)
    now = _et(2026, 11, 12, 4, 17)
    zero_vol_bar = Confirmed15mBar(
        symbol="AAPL",
        bar_time=datetime(2026, 11, 12, 4, 0),
        close=105.0,
        volume=0.0,
        avg_volume=0.0,
    )
    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new=AsyncMock(return_value=zero_vol_bar),
        ),
        patch("database.is_notification_enabled", return_value=True),
        patch("cogs.trading.price_volume_alert_monitor._now_et", return_value=now),
    ):
        await cog._evaluate_price_volume_alerts(include_extended=True)
    mock_bot.queue_dm.assert_called_once()
    await cog.cog_unload()
