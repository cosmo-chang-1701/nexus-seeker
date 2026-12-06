"""history_cache_expiry：依 interval × 交易時段決定歷史 K 線快取到期時間（純函式）。"""

from datetime import datetime

import pytest

from market_time import ny_tz
from services.market_data_service.caches import history_cache_expiry


def _ts(y: int, mo: int, d: int, h: int, mi: int) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=ny_tz).timestamp()


# 2026-10-07 為週三（一般交易日），10:07 ET 盤中
_NOW = _ts(2026, 10, 7, 10, 7)


@pytest.mark.parametrize(
    "interval,period,expected",
    [
        ("15m", "5d", _ts(2026, 10, 7, 10, 15)),
        ("1m", "1d", _ts(2026, 10, 7, 10, 8)),
        ("1h", "5d", _ts(2026, 10, 7, 10, 30)),
        ("1d", "5d", _NOW + 900),
        # 6 小時 TTL 會跨過收盤（10:07+6h=16:07），封頂於收盤＋60 秒
        ("1d", "1y", _ts(2026, 10, 7, 16, 1)),
    ],
)
def test_intraday_session_expiry(interval: str, period: str, expected: float) -> None:
    # abs 容差：預設 rel 容差對 epoch 秒約 1800 秒，會掩蓋 TTL 差異
    assert history_cache_expiry(interval, period, _NOW) == pytest.approx(
        expected, abs=1
    )


def test_long_daily_ttl_capped_at_close_plus_grace() -> None:
    """15:00 抓 1y/1d：6 小時 TTL 封頂於 16:01；短期日線的 15 分鐘也不跨過收盤。"""
    now = _ts(2026, 10, 7, 15, 0)
    assert history_cache_expiry("1d", "1y", now) == pytest.approx(
        _ts(2026, 10, 7, 16, 1), abs=1
    )
    assert history_cache_expiry("1d", "1mo", now) == pytest.approx(
        _ts(2026, 10, 7, 16, 1), abs=1
    )
    near = _ts(2026, 10, 7, 15, 55)
    assert history_cache_expiry("1d", "5d", near) == pytest.approx(
        _ts(2026, 10, 7, 16, 1), abs=1
    )
    # 未接近收盤時，短期日線仍是 15 分鐘
    assert history_cache_expiry("1d", "5d", now) == pytest.approx(now + 900, abs=1)


def test_last_bar_never_exceeds_close() -> None:
    now = _ts(2026, 10, 7, 15, 55)
    assert history_cache_expiry("15m", "5d", now) == pytest.approx(
        _ts(2026, 10, 7, 16, 0)
    )
    # 60m bar 的邊界 15:30 之後下一根是 16:30，需被收盤截斷
    now2 = _ts(2026, 10, 7, 15, 45)
    assert history_cache_expiry("1h", "5d", now2) == pytest.approx(
        _ts(2026, 10, 7, 16, 0)
    )


def test_expiry_is_exactly_bar_close_not_after() -> None:
    """到期須正好在 bar 收盤時刻：之後命中的舊快取最後一根是部分 K 棒。"""
    now = _ts(2026, 10, 7, 10, 7)
    assert history_cache_expiry("15m", "5d", now) == _ts(2026, 10, 7, 10, 15)


def test_fetch_inside_settle_grace_caches_only_until_grace_end() -> None:
    """抓取落在 bar 收盤後 60 秒寬限內：只快取到寬限結束（Yahoo 尚未定案）。"""
    now = _ts(2026, 10, 7, 10, 15) + 20
    assert history_cache_expiry("15m", "5d", now) == pytest.approx(
        _ts(2026, 10, 7, 10, 15) + 60
    )
    # 寬限剛結束：回到「下一根 bar 收盤」
    after = _ts(2026, 10, 7, 10, 15) + 60
    assert history_cache_expiry("15m", "5d", after) == pytest.approx(
        _ts(2026, 10, 7, 10, 30)
    )


def test_open_boundary_has_no_grace() -> None:
    """開盤時刻不是 bar 收盤，不套寬限；9:30:20 仍到期於 9:45。"""
    now = _ts(2026, 10, 7, 9, 30) + 20
    assert history_cache_expiry("15m", "5d", now) == pytest.approx(
        _ts(2026, 10, 7, 9, 45)
    )


def test_unknown_interval_is_conservative_in_session() -> None:
    assert history_cache_expiry("weird", "1y", _NOW) == pytest.approx(_NOW + 900)


def test_post_close_short_ttl_then_next_open_refresh() -> None:
    now = _ts(2026, 10, 7, 16, 10)
    assert history_cache_expiry("15m", "5d", now) == pytest.approx(now + 300)
    assert history_cache_expiry("1d", "1y", now) == pytest.approx(now + 300)
    late = _ts(2026, 10, 7, 17, 0)
    assert history_cache_expiry("1d", "1y", late) == pytest.approx(
        _ts(2026, 10, 8, 8, 30)
    )


def test_weekend_expires_next_monday_pre_open() -> None:
    sat = _ts(2026, 10, 10, 12, 0)  # 週六
    assert history_cache_expiry("1d", "1y", sat) == pytest.approx(
        _ts(2026, 10, 12, 8, 30)
    )
    # 週一 10/12 哥倫布日 NYSE 照常開市；改驗證感恩節週末 → 週一
    fri_after = _ts(2026, 11, 27, 20, 0)  # 提前收盤日 13:00 之後很久
    sat_thanks = _ts(2026, 11, 28, 9, 0)
    assert history_cache_expiry("1d", "1y", sat_thanks) == pytest.approx(
        _ts(2026, 11, 30, 8, 30)
    )
    assert history_cache_expiry("1d", "1y", fri_after) == pytest.approx(
        _ts(2026, 11, 30, 8, 30)
    )


def test_holiday_monday_skips_to_tuesday() -> None:
    # 2026-09-07 週一勞動節休市 → 週六的快取到週二 08:30
    sat = _ts(2026, 9, 5, 12, 0)
    assert history_cache_expiry("1d", "1y", sat) == pytest.approx(
        _ts(2026, 9, 8, 8, 30)
    )


def test_pre_open_windows() -> None:
    assert history_cache_expiry("1d", "1y", _ts(2026, 10, 7, 7, 0)) == pytest.approx(
        _ts(2026, 10, 7, 8, 30)
    )
    assert history_cache_expiry("1d", "1y", _ts(2026, 10, 7, 9, 0)) == pytest.approx(
        _ts(2026, 10, 7, 9, 30) + 60
    )


def test_half_day_post_close_window() -> None:
    # 2026-11-27 提前 13:00 收盤；13:05 落在「收盤後 30 分內」
    now = _ts(2026, 11, 27, 13, 5)
    assert history_cache_expiry("15m", "5d", now) == pytest.approx(now + 300)


def test_never_returns_past_time() -> None:
    now = _ts(2026, 10, 7, 8, 29) + 50  # 距 08:30 僅 10 秒
    assert history_cache_expiry("1d", "1y", now) >= now + 60


@pytest.mark.parametrize(
    "now,interval,expected",
    [
        # 週日 21:07 ET (OVERNIGHT，避開 21:05 收盤後 60s 寬限)：15m→21:15、5m→21:10、1h→22:00
        (_ts(2026, 10, 11, 21, 5), "15m", _ts(2026, 10, 11, 21, 15)),
        (_ts(2026, 10, 11, 21, 7), "5m", _ts(2026, 10, 11, 21, 10)),
        (_ts(2026, 10, 11, 21, 5), "1h", _ts(2026, 10, 11, 22, 0)),
        # 週三 01:07 ET (OVERNIGHT)
        (_ts(2026, 10, 7, 1, 7), "15m", _ts(2026, 10, 7, 1, 15)),
        # 週三 07:07 ET (PRE_MARKET)
        (_ts(2026, 10, 7, 7, 7), "15m", _ts(2026, 10, 7, 7, 15)),
        # 週三 17:07 ET (AFTER_HOURS，過了收盤後 30 分)
        (_ts(2026, 10, 7, 17, 7), "15m", _ts(2026, 10, 7, 17, 15)),
    ],
)
def test_extended_prepost_intraday_bar_alignment(
    now: float, interval: str, expected: float
) -> None:
    assert history_cache_expiry(interval, "5d", now, prepost=True) == pytest.approx(
        expected, abs=1
    )


def test_extended_prepost_settle_grace_and_window_end_caps() -> None:
    # 寬限內：21:15:20 → 21:16:00；寬限後：21:16:00 → 21:30:00
    in_grace = _ts(2026, 10, 11, 21, 15) + 20
    assert history_cache_expiry("15m", "5d", in_grace, prepost=True) == pytest.approx(
        _ts(2026, 10, 11, 21, 15) + 60
    )
    after_grace = _ts(2026, 10, 11, 21, 15) + 60
    assert history_cache_expiry(
        "15m", "5d", after_grace, prepost=True
    ) == pytest.approx(_ts(2026, 10, 11, 21, 30))

    # 視窗結束上限：OVERNIGHT 02:45 1h → 03:00 (MAINTENANCE 開始)
    assert history_cache_expiry(
        "1h", "5d", _ts(2026, 10, 7, 2, 45), prepost=True
    ) == pytest.approx(_ts(2026, 10, 7, 3, 0))
    # PRE_MARKET 09:15 1h → 09:30 (REGULAR 開盤)
    assert history_cache_expiry(
        "1h", "5d", _ts(2026, 10, 7, 9, 15), prepost=True
    ) == pytest.approx(_ts(2026, 10, 7, 9, 30))
    # AFTER_HOURS 19:30 1h → 20:00
    assert history_cache_expiry(
        "1h", "5d", _ts(2026, 10, 7, 19, 30), prepost=True
    ) == pytest.approx(_ts(2026, 10, 7, 20, 0))
    # 半日市 AFTER_HOURS 16:30 1h → 17:00
    assert history_cache_expiry(
        "1h", "5d", _ts(2026, 11, 27, 16, 30), prepost=True
    ) == pytest.approx(_ts(2026, 11, 27, 17, 0))


@pytest.mark.parametrize(
    "now",
    [
        _ts(2026, 10, 11, 20, 0),  # 週日 20:00 ET 夜盤開盤
        _ts(2026, 10, 7, 7, 0),  # 盤前
        _ts(2026, 10, 7, 17, 0),  # 盤後
    ],
)
def test_live_daily_periods_15m_ttl_during_23x5_extended(now: float) -> None:
    for period in ("1d", "2d", "5d"):
        assert history_cache_expiry("1d", period, now) == pytest.approx(
            now + 900, abs=1
        )


def test_live_daily_periods_capped_near_pre_open_and_open() -> None:
    # 08:25 距 08:30 僅 5 分 → 封頂於 08:30
    assert history_cache_expiry("1d", "5d", _ts(2026, 10, 7, 8, 25)) == pytest.approx(
        _ts(2026, 10, 7, 8, 30), abs=1
    )
    # 09:25 距 09:30+60s 僅 6 分 → 封頂於 09:31
    assert history_cache_expiry("1d", "5d", _ts(2026, 10, 7, 9, 25)) == pytest.approx(
        _ts(2026, 10, 7, 9, 30) + 60, abs=1
    )


def test_long_daily_and_rth_intraday_still_freeze_during_extended() -> None:
    for now, expected_refresh in (
        (_ts(2026, 10, 11, 21, 5), _ts(2026, 10, 12, 8, 30)),
        (_ts(2026, 10, 7, 7, 0), _ts(2026, 10, 7, 8, 30)),
        (_ts(2026, 10, 7, 17, 0), _ts(2026, 10, 8, 8, 30)),
    ):
        assert history_cache_expiry("1d", "1y", now) == pytest.approx(
            expected_refresh, abs=1
        )
        assert history_cache_expiry("1d", "1mo", now) == pytest.approx(
            expected_refresh, abs=1
        )
        assert history_cache_expiry("15m", "5d", now, prepost=False) == pytest.approx(
            expected_refresh, abs=1
        )


def test_maintenance_and_weekend_still_freeze() -> None:
    # MAINTENANCE 03:30 ET → 凍結至 08:30 ET
    maint = _ts(2026, 10, 7, 3, 30)
    assert history_cache_expiry("15m", "5d", maint, prepost=True) == pytest.approx(
        _ts(2026, 10, 7, 8, 30), abs=1
    )
    assert history_cache_expiry("1d", "5d", maint) == pytest.approx(
        _ts(2026, 10, 7, 8, 30), abs=1
    )

    # 週六休市 → 凍結至週一 08:30 ET
    sat = _ts(2026, 10, 10, 12, 0)
    assert history_cache_expiry("15m", "5d", sat, prepost=True) == pytest.approx(
        _ts(2026, 10, 12, 8, 30), abs=1
    )
    assert history_cache_expiry("1d", "5d", sat) == pytest.approx(
        _ts(2026, 10, 12, 8, 30), abs=1
    )
