"""v108 hy_oas_state 遷移、DAO 讀寫驗證、hy_oas_service 與 EOD 整合單元測試。"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from database.core import get_migrations
from database.hy_oas_state import load_hy_oas_state, save_hy_oas_state
from database.migrations import v108_add_hy_oas_state as mig_v108
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
)
from market_analysis.macro_signals import Indicator, IndicatorReading, Observation
from services import credit_spread_service, hy_oas_service, macro_signal_service


@pytest.fixture(autouse=True)
def clean_hy_oas_table(db_conn: Any) -> Any:
    db_conn.execute("DELETE FROM hy_oas_state")
    db_conn.commit()
    yield


def test_migration_v108_contract_and_table(db_conn: Any) -> None:
    assert mig_v108.version == 108
    assert mig_v108.description
    assert "CREATE TABLE IF NOT EXISTS hy_oas_state" in mig_v108.sql
    versions = [m["version"] for m in get_migrations() if m["version"] >= 100]
    assert 108 in versions
    tables = {
        r[0]
        for r in db_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "hy_oas_state" in tables


def test_migration_v108_check_constraints(db_conn: Any) -> None:
    base = (
        1,
        "NORMAL",
        "NORMAL",
        None,
        0,
        0,
        0,
        None,
        "",
    )
    insert_sql = (
        "INSERT INTO hy_oas_state (id, effective_tier, raw_tier, pending_tier, "
        "consecutive_breach_days, hysteresis_locked, recovery_streak_days, "
        "last_fred_date, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )

    bad_rows = [
        (2, *base[1:]),  # 單例 id=1 限制
        (1, "BAD", "NORMAL", *base[3:]),  # effective_tier CHECK
        (1, "NORMAL", "BAD", *base[3:]),  # raw_tier CHECK
        (1, "NORMAL", "NORMAL", "BAD", *base[4:]),  # pending_tier CHECK
        (1, "NORMAL", "NORMAL", None, -1, 0, 0, None, ""),  # breach_days >= 0
        (1, "NORMAL", "NORMAL", None, 0, 2, 0, None, ""),  # hysteresis_locked IN (0,1)
        (1, "NORMAL", "NORMAL", None, 0, 0, -1, None, ""),  # recovery_streak_days >= 0
    ]
    for bad in bad_rows:
        with pytest.raises(sqlite3.IntegrityError):
            db_conn.execute(insert_sql, bad)


@pytest.mark.asyncio
async def test_dao_roundtrip_and_sanitization(db_conn: Any) -> None:
    assert load_hy_oas_state() is None

    state = HyOasState(
        effective_tier=TIER_REDUCE,
        raw_tier=TIER_SYSTEMIC,
        pending_tier=TIER_SYSTEMIC,
        consecutive_breach_days=1,
        hysteresis_locked=True,
        recovery_streak_days=3,
        last_fred_date=date(2026, 12, 15),
        hy_oas=462.0,
        hy_oas_1m=80.0,
        ig_oas=115.0,
        ig_oas_1m=18.0,
        hy_ig_spread=347.0,
        hy_ig_spread_1m=62.0,
        vts_ratio=1.03,
        reason="測試狀態",
    )
    await save_hy_oas_state(state)
    loaded = load_hy_oas_state()
    assert loaded == state

    # 非有限數值寫入時清為 None
    nan_state = HyOasState(
        effective_tier=TIER_NORMAL,
        raw_tier=TIER_NORMAL,
        pending_tier=None,
        consecutive_breach_days=0,
        hysteresis_locked=False,
        recovery_streak_days=0,
        last_fred_date=None,
        hy_oas=float("nan"),
        vts_ratio=float("inf"),
        reason="清理測試",
    )
    await save_hy_oas_state(nan_state)
    loaded_nan = load_hy_oas_state()
    assert loaded_nan is not None
    assert loaded_nan.hy_oas is None
    assert loaded_nan.vts_ratio is None


@pytest.mark.parametrize(
    "bad_row",
    [
        (
            "INVALID",
            "NORMAL",
            None,
            0,
            0,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "INVALID",
            None,
            0,
            0,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "NORMAL",
            "INVALID",
            0,
            0,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "NORMAL",
            None,
            -1,
            0,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "NORMAL",
            None,
            0,
            2,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "NORMAL",
            None,
            0,
            0,
            -1,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "NORMAL",
            None,
            0,
            0,
            0,
            "bad-date",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "NORMAL",
            None,
            0,
            0,
            0,
            None,
            float("nan"),
            None,
            None,
            None,
            None,
            None,
            None,
            "",
        ),
        (
            "NORMAL",
            "NORMAL",
            None,
            0,
            0,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            123,
        ),
    ],
)
def test_dao_load_rejects_corrupted_row(bad_row: tuple[Any, ...]) -> None:
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = bad_row
    fake_conn = MagicMock()
    fake_conn.cursor.return_value = fake_cur
    with patch("database.hy_oas_state.get_read_connection", return_value=fake_conn):
        with pytest.raises(ValueError):
            load_hy_oas_state()
    fake_conn.close.assert_called_once()


def test_observation_from_credit_spreads_parsing() -> None:
    obs = hy_oas_service.observation_from_credit_spreads(
        {
            "hy": {"bps": 462, "change_1m_bps": 80, "obs_date": "2026-12-15"},
            "ig": {"bps": 115, "change_1m_bps": 18, "obs_date": "2026-12-15"},
        },
        vts_ratio=1.04,
    )
    assert obs.hy_oas == 462.0
    assert obs.hy_oas_1m == 80.0
    assert obs.ig_oas == 115.0
    assert obs.ig_oas_1m == 18.0
    assert obs.hy_ig_spread == 347.0
    assert obs.hy_ig_spread_1m == 62.0
    assert obs.as_of_date == date(2026, 12, 15)
    assert obs.vts_ratio == 1.04

    # 異常欄位安全轉為 None，不計算單側缺失的 hy_ig_spread
    bad = hy_oas_service.observation_from_credit_spreads(
        {
            "hy": {"bps": True, "change_1m_bps": float("nan"), "obs_date": "invalid"},
            "ig": None,
        },
        vts_ratio=False,
    )
    assert bad.hy_oas is None
    assert bad.hy_oas_1m is None
    assert bad.ig_oas is None
    assert bad.hy_ig_spread is None
    assert bad.as_of_date is None
    assert bad.vts_ratio is None


def test_extract_credit_spread_summary_helper() -> None:
    summary = credit_spread_service.extract_credit_spread_summary(
        {
            "hy": {"bps": 430, "change_1m_bps": 65, "obs_date": "2026-12-15"},
            "ig": {"bps": 100, "change_1m_bps": 12, "obs_date": "2026-12-15"},
        }
    )
    assert summary == {
        "hy_oas": 430.0,
        "hy_oas_1m": 65.0,
        "ig_oas": 100.0,
        "ig_oas_1m": 12.0,
        "hy_ig_spread": 330.0,
        "hy_ig_spread_1m": 53.0,
    }


@pytest.mark.asyncio
async def test_hy_oas_service_strict_and_refresh_flow(db_conn: Any) -> None:
    # 空白資料表 -> (INITIAL_HY_OAS_STATE, True)
    state, ok = await hy_oas_service.get_hy_oas_state_strict()
    assert state == INITIAL_HY_OAS_STATE and ok is True

    # 未傳 credit_spreads 時自動呼叫 get_credit_spreads() 並寫入 DB
    spreads = {
        "hy": {"bps": 462, "change_1m_bps": 80, "obs_date": "2026-12-15"},
        "ig": {"bps": 115, "change_1m_bps": 18, "obs_date": "2026-12-15"},
    }
    with patch.object(
        hy_oas_service, "get_credit_spreads", new=AsyncMock(return_value=spreads)
    ):
        updated = await hy_oas_service.refresh_and_evaluate_hy_oas()
    assert updated.effective_tier == TIER_REDUCE
    assert updated.hysteresis_locked is True
    assert await hy_oas_service.get_hy_oas_state() == updated

    # 同日重複呼叫不變，不重寫 DB
    with patch.object(
        hy_oas_service, "save_hy_oas_state", new=AsyncMock()
    ) as save_mock:
        again = await hy_oas_service.refresh_and_evaluate_hy_oas(credit_spreads=spreads)
    assert again == updated
    save_mock.assert_not_awaited()

    # DB 讀取失敗 -> strict 回傳 (INITIAL, False)，refresh 不得覆寫資料庫
    with (
        patch.object(
            hy_oas_service, "load_hy_oas_state", side_effect=RuntimeError("db fail")
        ),
        patch.object(
            hy_oas_service, "save_hy_oas_state", new=AsyncMock()
        ) as save_on_err,
    ):
        fail_state, fail_ok = await hy_oas_service.get_hy_oas_state_strict()
        assert fail_state == HY_OAS_UNAVAILABLE_STATE and fail_ok is False
        res = await hy_oas_service.refresh_and_evaluate_hy_oas(credit_spreads=spreads)
        assert res == HY_OAS_UNAVAILABLE_STATE
        save_on_err.assert_not_awaited()

    # get_credit_spreads 拋錯也不往外拋，並保留已持久化狀態（不 fail-open 回 NORMAL）
    with patch.object(
        hy_oas_service,
        "get_credit_spreads",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        fallback = await hy_oas_service.refresh_and_evaluate_hy_oas()
    assert fallback == updated

    # save_hy_oas_state 失敗時亦保留既有持久化 prev 狀態，不往外拋
    next_day_spreads = {
        "hy": {"bps": 350, "change_1m_bps": 10, "obs_date": "2026-12-16"},
        "ig": {"bps": 95, "change_1m_bps": 2, "obs_date": "2026-12-16"},
    }
    with patch.object(
        hy_oas_service,
        "save_hy_oas_state",
        new=AsyncMock(side_effect=RuntimeError("write fail")),
    ):
        after_save_err = await hy_oas_service.refresh_and_evaluate_hy_oas(
            credit_spreads=next_day_spreads
        )
    assert after_save_err == updated


@pytest.mark.asyncio
async def test_macro_signal_job_updates_hy_oas_eod_and_isolates_failure(
    db_conn: Any,
) -> None:
    bot = MagicMock()
    bot._is_leader_instance = True
    td = date(2026, 12, 15)

    hy_obs = [
        Observation(td - timedelta(days=35), 3.90, td - timedelta(days=34)),
        Observation(td - timedelta(days=1), 4.25, td),
        # 尚未公布（前視防護）不得被計入
        Observation(td, 6.00, td + timedelta(days=1)),
    ]
    ig_obs = [
        Observation(td - timedelta(days=35), 0.90, td - timedelta(days=34)),
        Observation(td - timedelta(days=1), 1.00, td),
    ]
    obs_map: dict[str, list[Observation]] = {
        sid: [] for sid in macro_signal_service.FRED_SERIES
    }
    obs_map["BAMLH0A0HYM2"] = hy_obs
    obs_map["BAMLC0A0CM"] = ig_obs

    vts_reading = IndicatorReading(Indicator.VIX_TERM_INVERSION, 1.05, True, td, td)

    with (
        patch.object(
            macro_signal_service,
            "refresh_fred_observations",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            macro_signal_service,
            "load_observations",
            side_effect=lambda sid: obs_map.get(sid, []),
        ),
        patch.object(
            macro_signal_service,
            "_market_readings",
            new=AsyncMock(return_value=[vts_reading]),
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
    ):
        await macro_signal_service.run_macro_signal_job(bot, td)

    saved = load_hy_oas_state()
    assert saved is not None
    assert saved.effective_tier == TIER_CAUTION
    assert saved.hy_oas == 425.0
    assert saved.vts_ratio == 1.05
    assert saved.last_fred_date == td - timedelta(days=1)

    # 若 HY OAS 更新失敗，不得影響 run_macro_signal_job 回傳確認結果
    with (
        patch.object(
            macro_signal_service,
            "refresh_fred_observations",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            macro_signal_service,
            "load_observations",
            side_effect=lambda sid: obs_map.get(sid, []),
        ),
        patch.object(
            macro_signal_service,
            "_market_readings",
            new=AsyncMock(return_value=[vts_reading]),
        ),
        patch.object(
            hy_oas_service,
            "refresh_and_evaluate_hy_oas",
            new=AsyncMock(side_effect=RuntimeError("hy oas fail")),
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
    ):
        confirmed = await macro_signal_service.run_macro_signal_job(
            bot, td + timedelta(days=1)
        )
    assert confirmed is None
    raw_row = db_conn.execute(
        "SELECT raw_state FROM macro_regime_log WHERE trading_date = ?",
        ((td + timedelta(days=1)).isoformat(),),
    ).fetchone()
    assert raw_row == ("WORST",)
