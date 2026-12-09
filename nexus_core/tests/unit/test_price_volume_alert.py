"""Unit tests for the price-volume breakout alert feature."""

from typing import Any
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from pydantic import ValidationError

import market_time
from database.notifications import ALL_NOTIFICATION_KEYS, PRESET_PROFILES
from database.price_volume_watch import (
    PriceVolumeWatch,
    WatchDirection,
    WatchLimitExceededError,
    delete_watch,
    get_all_watches,
    get_user_watches,
    upsert_watch,
)
from market_analysis.price_volume_alert import (
    Confirmed15mBar,
    evaluate_watch_trigger,
    get_confirmed_15m_bar,
    trim_to_confirmed_15m_bars,
)
from cogs.embed_builders.alert_embeds import create_price_volume_alert_embed
from cogs.trading.price_volume_alert_monitor import PriceVolumeAlertMonitorCog


def _make_15m_df(
    last_bar_age_minutes: float,
    num_bars: int = 22,
    last_close: float = 100.0,
    last_volume: float = 1000.0,
    lookback_volume: float = 100.0,
) -> pd.DataFrame:
    """建立一份 15 分鐘 K 線 DataFrame，最後一根的「起始時間」在
    `last_bar_age_minutes` 分鐘前，其餘全部往前推 15 分鐘一根。
    """
    now_naive = datetime.now(market_time.ny_tz).replace(tzinfo=None)
    last_bar_start = now_naive - timedelta(minutes=last_bar_age_minutes)
    idx = [last_bar_start - timedelta(minutes=15 * i) for i in range(num_bars)][::-1]

    closes = [50.0] * (num_bars - 1) + [last_close]
    volumes = [lookback_volume] * (num_bars - 1) + [last_volume]

    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes,
            "Low": closes,
            "Close": closes,
            "Volume": volumes,
        },
        index=pd.DatetimeIndex(idx),
    )


# ============================================================================
# 1. get_confirmed_15m_bar — bar-completeness tests
# ============================================================================


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_excludes_forming_bar() -> None:
    """盤中查詢時，最後一根尚未收盤 (起始時間 + 15分 > 現在)，應改用倒數第二根。"""
    df = _make_15m_df(
        last_bar_age_minutes=5,  # 5 分鐘前開始，尚未收盤
        last_close=999.0,
        last_volume=999999.0,
    )

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is not None
    # 應使用倒數第二根 (bar_time == df.index[-2])，不可用尚在成型的最後一根
    assert bar.bar_time == df.index[-2].to_pydatetime()
    assert bar.close == 50.0
    assert bar.close != 999.0


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_uses_last_bar_when_closed() -> None:
    """最後一根起始時間 + 15分 已過去，代表已收盤，應直接使用最後一根。"""
    df = _make_15m_df(
        last_bar_age_minutes=20,  # 20 分鐘前開始，已收盤
        last_close=123.45,
        last_volume=5000.0,
        lookback_volume=1000.0,
    )

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is not None
    assert bar.bar_time == df.index[-1].to_pydatetime()
    assert bar.close == 123.45
    assert bar.volume == 5000.0
    assert bar.avg_volume == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_force_refresh_used() -> None:
    """必須繞過快取，確保排程不會拿到過期資料。"""
    df = _make_15m_df(last_bar_age_minutes=20)

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        await get_confirmed_15m_bar("AAPL")

    mock_hist.assert_called_once()
    _, kwargs = mock_hist.call_args
    assert kwargs["force_refresh"] is True
    assert kwargs["interval"] == "15m"


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_insufficient_data_returns_none() -> None:
    """資料不足 20+2 根時應回傳 None，不誤判。"""
    df = _make_15m_df(last_bar_age_minutes=20, num_bars=10)

    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is None


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_empty_df_returns_none() -> None:
    """空 DataFrame (抓取失敗/無資料) 應回傳 None。"""
    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.return_value = pd.DataFrame()
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is None


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_fetch_exception_returns_none() -> None:
    """抓取拋出例外應被攔截並回傳 None，而非讓例外向外傳遞。"""
    with patch(
        "services.market_data_service.get_history_df", new_callable=AsyncMock
    ) as mock_hist:
        mock_hist.side_effect = Exception("network error")
        bar = await get_confirmed_15m_bar("AAPL")

    assert bar is None


# ============================================================================
# 2. evaluate_watch_trigger — threshold comparison tests
# ============================================================================


def _bar(close: float, volume: float, avg_volume: float) -> Confirmed15mBar:
    return Confirmed15mBar(
        symbol="AAPL",
        bar_time=datetime.now(),
        close=close,
        volume=volume,
        avg_volume=avg_volume,
    )


def test_evaluate_watch_trigger_above_both_pass() -> None:
    bar = _bar(close=110.0, volume=3000.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=1.5,
        )
        is True
    )


def test_evaluate_watch_trigger_above_price_fails() -> None:
    bar = _bar(close=90.0, volume=3000.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=1.5,
        )
        is False
    )


def test_evaluate_watch_trigger_above_volume_fails() -> None:
    bar = _bar(close=110.0, volume=1200.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=1.5,
        )
        is False
    )


def test_evaluate_watch_trigger_below_both_pass() -> None:
    bar = _bar(close=90.0, volume=3000.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar,
            target_price=100.0,
            direction=WatchDirection.BELOW,
            volume_multiplier=1.5,
        )
        is True
    )


def test_evaluate_watch_trigger_below_price_fails() -> None:
    bar = _bar(close=110.0, volume=3000.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar,
            target_price=100.0,
            direction=WatchDirection.BELOW,
            volume_multiplier=1.5,
        )
        is False
    )


def test_evaluate_watch_trigger_zero_avg_volume_fails() -> None:
    bar = _bar(close=110.0, volume=3000.0, avg_volume=0.0)
    assert (
        evaluate_watch_trigger(
            bar,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=1.5,
        )
        is False
    )


def test_evaluate_watch_trigger_zero_volume_multiplier_passes() -> None:
    # 設為 0 時為純價格警報，即使 volume=0 或 avg_volume=0 只要價格達標即觸發
    bar = _bar(close=110.0, volume=0.0, avg_volume=0.0)
    assert (
        evaluate_watch_trigger(
            bar,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=0.0,
        )
        is True
    )

    # 設為 0 但價格不符時仍不觸發
    bar_fail = _bar(close=90.0, volume=5000.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar_fail,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=0.0,
        )
        is False
    )


def test_evaluate_watch_trigger_one_volume_multiplier() -> None:
    # 設為 1.0 時成交量需達到均量
    bar_pass = _bar(close=110.0, volume=1000.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar_pass,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=1.0,
        )
        is True
    )

    bar_fail = _bar(close=110.0, volume=999.0, avg_volume=1000.0)
    assert (
        evaluate_watch_trigger(
            bar_fail,
            target_price=100.0,
            direction=WatchDirection.ABOVE,
            volume_multiplier=1.0,
        )
        is False
    )


# ============================================================================
# 3. PriceVolumeWatch model & CRUD tests
# ============================================================================


def test_price_volume_watch_defaults_and_rounding() -> None:
    watch = PriceVolumeWatch(user_id=1, symbol="aapl", target_price=100.456)
    assert watch.symbol == "AAPL"
    assert watch.target_price == 100.46
    assert watch.direction == WatchDirection.ABOVE
    assert watch.volume_multiplier == 1.5

    # 測試允許 0 與 1.0
    watch_zero = PriceVolumeWatch(
        user_id=1, symbol="NVDA", target_price=120.0, volume_multiplier=0
    )
    assert watch_zero.volume_multiplier == 0.0

    watch_one = PriceVolumeWatch(
        user_id=1, symbol="NVDA", target_price=120.0, volume_multiplier=1.0
    )
    assert watch_one.volume_multiplier == 1.0


def test_price_volume_watch_validation_error() -> None:
    with pytest.raises(ValidationError):
        PriceVolumeWatch(user_id=1, symbol="AAPL", target_price=-5.0)
    with pytest.raises(ValidationError):
        PriceVolumeWatch(
            user_id=1, symbol="AAPL", target_price=100.0, volume_multiplier=10.0
        )
    with pytest.raises(ValidationError):
        PriceVolumeWatch(
            user_id=1, symbol="AAPL", target_price=100.0, volume_multiplier=-0.1
        )


@pytest.mark.asyncio
async def test_upsert_get_delete_watch(db_conn: Any) -> None:
    uid = 555111
    watch = await upsert_watch(uid, "TSLA", 250.0, WatchDirection.ABOVE, 1.5)
    assert watch.symbol == "TSLA"

    watches = get_user_watches(uid)
    assert len(watches) == 1
    assert watches[0].target_price == 250.0

    # upsert 同一標的應更新而非新增第二筆
    await upsert_watch(uid, "tsla", 260.0, WatchDirection.BELOW, 2.0)
    watches = get_user_watches(uid)
    assert len(watches) == 1
    assert watches[0].target_price == 260.0
    assert watches[0].direction == WatchDirection.BELOW

    removed = await delete_watch(uid, "TSLA")
    assert removed is True
    assert get_user_watches(uid) == []

    removed_again = await delete_watch(uid, "TSLA")
    assert removed_again is False


@pytest.mark.asyncio
async def test_upsert_watch_limit_exceeded(db_conn: Any) -> None:
    uid = 555222
    for i in range(15):
        await upsert_watch(uid, f"SYM{i}", 100.0)

    with pytest.raises(WatchLimitExceededError):
        await upsert_watch(uid, "OVERFLOW", 100.0)

    # 更新既有標的不應受上限阻擋
    updated = await upsert_watch(uid, "SYM0", 150.0)
    assert updated.target_price == 150.0


@pytest.mark.asyncio
async def test_get_all_watches_spans_users(db_conn: Any) -> None:
    await upsert_watch(1, "AAPL", 200.0)
    await upsert_watch(2, "AAPL", 210.0)
    await upsert_watch(2, "MSFT", 400.0)

    all_watches = get_all_watches()
    assert len(all_watches) == 3
    symbols = {(w.user_id, w.symbol) for w in all_watches}
    assert (1, "AAPL") in symbols
    assert (2, "AAPL") in symbols
    assert (2, "MSFT") in symbols


# ============================================================================
# 4. Embed builder tests
# ============================================================================


def test_create_price_volume_alert_embed_above() -> None:
    watch = PriceVolumeWatch(
        user_id=1,
        symbol="AAPL",
        target_price=230.0,
        direction=WatchDirection.ABOVE,
        volume_multiplier=1.5,
    )
    bar = Confirmed15mBar(
        symbol="AAPL",
        bar_time=datetime(2026, 8, 19, 10, 30),
        close=231.5,
        volume=250000.0,
        avg_volume=100000.0,
    )

    embed = create_price_volume_alert_embed(watch, bar)
    assert embed.title is not None and "突破" in embed.title

    fields = {
        str(f.name): str(f.value)
        for f in embed.fields
        if f.name is not None and f.value is not None
    }
    for fname, fval in fields.items():
        assert fval.startswith("```ansi\n"), f"Field {fname} must start with ```ansi"
        assert fval.endswith("\n```"), f"Field {fname} must end with ```"

    assert "🎯 觸發事件" in fields
    assert "$231.50" in fields["🎯 觸發事件"]
    assert "$230.00" in fields["🎯 觸發事件"]


def test_create_price_volume_alert_embed_below() -> None:
    watch = PriceVolumeWatch(
        user_id=1,
        symbol="TSLA",
        target_price=200.0,
        direction=WatchDirection.BELOW,
        volume_multiplier=2.0,
    )
    bar = Confirmed15mBar(
        symbol="TSLA",
        bar_time=datetime(2026, 8, 19, 10, 30),
        close=195.0,
        volume=300000.0,
        avg_volume=100000.0,
    )

    embed = create_price_volume_alert_embed(watch, bar)
    assert embed.title is not None and "跌破" in embed.title


def test_create_price_volume_alert_embed_zero_multiplier() -> None:
    watch = PriceVolumeWatch(
        user_id=1,
        symbol="NVDA",
        target_price=125.0,
        direction=WatchDirection.ABOVE,
        volume_multiplier=0.0,
    )
    bar = Confirmed15mBar(
        symbol="NVDA",
        bar_time=datetime(2026, 8, 19, 10, 30),
        close=126.0,
        volume=50000.0,
        avg_volume=100000.0,
    )

    embed = create_price_volume_alert_embed(watch, bar)
    fields = {
        str(f.name): str(f.value)
        for f in embed.fields
        if f.name is not None and f.value is not None
    }
    assert "🎯 觸發事件" in fields
    assert "無放量門檻限制" in fields["🎯 觸發事件"]


# ============================================================================
# 5. Scheduler dedup & dispatch tests
# ============================================================================


@pytest.fixture
def mock_bot() -> Any:
    bot = MagicMock()
    bot._is_leader_instance = True
    bot.queue_dm = AsyncMock()
    bot.wait_until_ready = AsyncMock()
    return bot


@pytest.mark.asyncio
async def test_monitor_dispatches_and_dedups(mock_bot: Any, db_conn: Any) -> None:
    """同一 user+symbol 當日第二次評估不應重複發送 DM。"""
    uid = 777333
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)

    triggering_bar = Confirmed15mBar(
        symbol="AAPL",
        bar_time=datetime(2026, 11, 11, 10, 0),
        close=110.0,
        volume=3000.0,
        avg_volume=1000.0,
    )

    cog = PriceVolumeAlertMonitorCog(mock_bot)

    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new_callable=AsyncMock,
        ) as mock_get_bar,
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "cogs.trading.price_volume_alert_monitor._now_et",
            return_value=datetime(2026, 11, 11, 10, 3, tzinfo=market_time.ny_tz),
        ),
    ):
        mock_get_bar.return_value = triggering_bar

        await cog._evaluate_price_volume_alerts()
        mock_bot.queue_dm.assert_called_once()

        # 第二次評估應被 KV cache 去重擋下，不再重複發送
        mock_bot.queue_dm.reset_mock()
        await cog._evaluate_price_volume_alerts()
        mock_bot.queue_dm.assert_not_called()

    await cog.cog_unload()


@pytest.mark.asyncio
async def test_monitor_notify_false_writes_no_dedup_flag(
    mock_bot: Any, db_conn: Any
) -> None:
    """notify() 回傳 False（未入列）時不得寫入去重旗標，下次評估仍可重送。"""
    uid = 777334
    await upsert_watch(uid, "AAPL", 100.0, WatchDirection.ABOVE, 1.5)
    triggering_bar = Confirmed15mBar(
        symbol="AAPL",
        bar_time=datetime(2026, 11, 11, 10, 0),
        close=110.0,
        volume=3000.0,
        avg_volume=1000.0,
    )
    cog = PriceVolumeAlertMonitorCog(mock_bot)

    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new_callable=AsyncMock,
            return_value=triggering_bar,
        ),
        patch(
            "cogs.trading.price_volume_alert_monitor.notify",
            new_callable=AsyncMock,
            return_value=False,
        ) as mock_notify,
        patch("database.save_kv_cache", new_callable=AsyncMock) as mock_save,
        patch(
            "cogs.trading.price_volume_alert_monitor._now_et",
            return_value=datetime(2026, 11, 11, 10, 3, tzinfo=market_time.ny_tz),
        ),
    ):
        await cog._evaluate_price_volume_alerts()

        assert mock_notify.await_count >= 1
        assert (
            mock_notify.await_args_list[-1]
            .kwargs["dedup_key"]
            .startswith(f"price_volume_alert_{uid}_AAPL_")
        )
        mock_save.assert_not_called()

    await cog.cog_unload()


@pytest.mark.asyncio
async def test_monitor_skips_when_notification_disabled(
    mock_bot: Any, db_conn: Any
) -> None:
    uid = 777444
    await upsert_watch(uid, "MSFT", 100.0, WatchDirection.ABOVE, 1.5)

    triggering_bar = Confirmed15mBar(
        symbol="MSFT",
        bar_time=datetime(2026, 11, 11, 10, 0),
        close=110.0,
        volume=3000.0,
        avg_volume=1000.0,
    )

    cog = PriceVolumeAlertMonitorCog(mock_bot)

    with (
        patch(
            "cogs.trading.price_volume_alert_monitor.get_confirmed_15m_bar",
            new_callable=AsyncMock,
        ) as mock_get_bar,
        patch("database.is_notification_enabled", return_value=False),
        patch(
            "cogs.trading.price_volume_alert_monitor._now_et",
            return_value=datetime(2026, 11, 11, 10, 3, tzinfo=market_time.ny_tz),
        ),
    ):
        mock_get_bar.return_value = triggering_bar
        await cog._evaluate_price_volume_alerts()
        mock_bot.queue_dm.assert_not_called()

    await cog.cog_unload()


# ============================================================================
# 6. Notification toggle registration tests
# ============================================================================


def test_price_volume_watch_notification_key_registered() -> None:
    assert "alpha_price_volume_watch" in ALL_NOTIFICATION_KEYS
    assert PRESET_PROFILES["all_on"]["alpha_price_volume_watch"] is True
    assert PRESET_PROFILES["all_off"]["alpha_price_volume_watch"] is False
    assert PRESET_PROFILES["focus"]["alpha_price_volume_watch"] is False
    assert PRESET_PROFILES["mute_intraday"]["alpha_price_volume_watch"] is False


# ----------------------------------------------------------------------
# trim_to_confirmed_15m_bars：get_confirmed_15m_bar 與 dynamic_rollover
# 左側鐵律/Regime 分類器共用的單一「已收盤 K 棒」截斷定義
# ----------------------------------------------------------------------


def test_trim_to_confirmed_15m_bars_drops_forming_last_bar() -> None:
    """最後一根仍在成型 (起始時間距今未滿 15 分鐘) 時必須被截掉。"""
    df = _make_15m_df(last_bar_age_minutes=5.0, num_bars=22)
    trimmed = trim_to_confirmed_15m_bars(df)
    assert trimmed is not None
    assert len(trimmed) == len(df) - 1
    assert trimmed.index[-1] == df.index[-2]


def test_trim_to_confirmed_15m_bars_keeps_closed_last_bar() -> None:
    """最後一根已收盤時應原樣保留，不得誤砍一根。"""
    df = _make_15m_df(last_bar_age_minutes=20.0, num_bars=22)
    trimmed = trim_to_confirmed_15m_bars(df)
    assert trimmed is not None
    assert len(trimmed) == len(df)
    assert trimmed.index[-1] == df.index[-1]


def test_trim_to_confirmed_15m_bars_non_datetime_index_fails_safe() -> None:
    """索引非日期型別時無從判定收盤狀態，一律 fail-safe 回傳 None，而非退回
    「假設已收盤」讓成型中的 K 棒重新溜進判定。"""
    df = pd.DataFrame({"Close": [1.0] * 25, "Volume": [1.0] * 25})
    assert trim_to_confirmed_15m_bars(df) is None


def test_trim_to_confirmed_15m_bars_insufficient_bars_returns_none() -> None:
    """截斷後不足 20 根回看均量基準時回傳 None。"""
    df = _make_15m_df(last_bar_age_minutes=5.0, num_bars=21)
    assert trim_to_confirmed_15m_bars(df) is None


# ============================================================================
# Alpaca 串流資料來源分派 (影子模式 / live 模式)
# ============================================================================


def _stream_bar(symbol: str) -> Confirmed15mBar:
    return Confirmed15mBar(
        symbol=symbol,
        bar_time=datetime(2026, 9, 22, 10, 0),
        close=777.0,
        volume=9000.0,
        avg_volume=1000.0,
    )


@pytest.mark.asyncio
async def test_shadow_mode_decides_with_yfinance_even_when_stream_has_bar() -> None:
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch("config.ALPACA_PV_ALERT_LIVE", False),
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            return_value=_stream_bar("AAPL"),
        ),
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")
    assert bar is not None
    assert bar.close != 777.0
    mock_hist.assert_called_once()


@pytest.mark.asyncio
async def test_live_mode_uses_stream_for_large_cap_only() -> None:
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch("config.ALPACA_PV_ALERT_LIVE", True),
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            side_effect=lambda s: _stream_bar(s),
        ),
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        large = await get_confirmed_15m_bar("AAPL")
        small = await get_confirmed_15m_bar("SOFI")
    assert large is not None and large.close == 777.0
    assert small is not None and small.close != 777.0
    mock_hist.assert_called_once()


@pytest.mark.asyncio
async def test_live_mode_falls_back_to_yfinance_without_stream_bar() -> None:
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch("config.ALPACA_PV_ALERT_LIVE", True),
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            return_value=None,
        ),
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")
    assert bar is not None and bar.close != 777.0


def test_stream_bar_conversion_is_tz_naive_eastern() -> None:
    from datetime import timezone

    from market_analysis.price_volume_alert import get_confirmed_15m_bar_from_stream
    from market_analysis.stream_bars import Bar15m

    start = datetime(2026, 9, 22, 14, 0, tzinfo=timezone.utc)
    fake = MagicMock()
    fake.get_confirmed_15m_bar.return_value = (
        Bar15m(start=start, open=1.0, high=2.0, low=0.5, close=1.5, volume=300.0),
        100.0,
    )
    with patch("services.alpaca_stream_service.get_stream_service", return_value=fake):
        bar = get_confirmed_15m_bar_from_stream("AAPL")
    assert bar is not None
    assert bar.bar_time == datetime(2026, 9, 22, 10, 0)
    assert bar.bar_time.tzinfo is None
    assert (bar.volume, bar.avg_volume, bar.close) == (300.0, 100.0, 1.5)


def test_pv_alert_schedule_times() -> None:
    """價量監測觸發時間點固定為每小時 :02/:17/:32/:47 (ET)。"""
    from cogs.trading.price_volume_alert_monitor import _pv_alert_times

    assert len(_pv_alert_times) == 24 * 4
    assert {t.minute for t in _pv_alert_times} == {2, 17, 32, 47}
    assert {t.hour for t in _pv_alert_times} == set(range(24))
    assert all(t.tzinfo is not None and t.second == 0 for t in _pv_alert_times)


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_extended_uses_prepost_and_skips_stream() -> None:
    """延長／夜盤模式（include_extended=True）應跳過 RTH 串流並傳入 prepost=True。"""
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch("config.ALPACA_PV_ALERT_LIVE", True),
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            return_value=_stream_bar("AAPL"),
        ) as mock_stream,
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL", include_extended=True)

    mock_stream.assert_not_called()
    mock_hist.assert_called_once_with(
        "AAPL",
        period="5d",
        interval="15m",
        force_refresh=True,
        prepost=True,
    )
    assert bar is not None
    assert bar.close != 777.0


@pytest.mark.asyncio
async def test_get_confirmed_15m_bar_default_preserves_history_signature() -> None:
    """預設 include_extended=False 時應維持原有 get_history_df 呼叫簽名（不傳 prepost）。"""
    df = _make_15m_df(last_bar_age_minutes=20)
    with (
        patch("config.ALPACA_PV_ALERT_LIVE", False),
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar_from_stream",
            return_value=None,
        ),
        patch(
            "services.market_data_service.get_history_df", new_callable=AsyncMock
        ) as mock_hist,
    ):
        mock_hist.return_value = df
        bar = await get_confirmed_15m_bar("AAPL")

    mock_hist.assert_called_once_with(
        "AAPL",
        period="5d",
        interval="15m",
        force_refresh=True,
    )
    assert bar is not None
