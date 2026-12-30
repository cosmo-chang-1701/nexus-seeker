"""單元測試：v117 遷移與 Tier 1 EMA 出場狀態的讀寫。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

import config
import database.core as core
from database import push_engine_state as push_state
from database.migrations import v117_add_tier1_ema_exit_state as mig


def test_v117_metadata_and_registered() -> None:
    assert mig.version == 117
    assert mig.description
    assert 117 in [m["version"] for m in core.get_migrations()]


def test_upgrade_from_v116_keeps_rows_and_reruns(tmp_path: Path) -> None:
    db_path = str(tmp_path / "upgrade.db")
    before = [m for m in core.get_migrations() if m["version"] <= 116]
    with patch.object(config, "DB_NAME", db_path):
        with patch.object(core, "MIGRATIONS", before):
            core.run_migrations()
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO push_engine_positions (user_id, mode, symbol, channel) "
                "VALUES (1, 'DRY_RUN', 'NVDA', 'CH1')"
            )
            conn.commit()
            core.run_migrations()

            assert conn.execute(
                "SELECT MAX(version) FROM schema_versions"
            ).fetchone() == (118,)
            conn.executescript(mig.sql)
            mig.migrate_data(conn)
            conn.commit()
            assert conn.execute(
                "SELECT symbol, ema21_reminder_streak_start, ema21_exempt_through "
                "FROM push_engine_positions"
            ).fetchall() == [("NVDA", None, None)]
            assert conn.execute(
                "SELECT COUNT(*) FROM push_engine_rule_activation"
            ).fetchone() == (0,)
        finally:
            conn.close()


@pytest.mark.asyncio
async def test_first_activation_wins_and_sync_keeps_reminder() -> None:
    mode, rule = push_state.MODE_DRY_RUN, push_state.RULE_TIER1_EMA_EXIT
    assert push_state.get_rule_activation(mode, rule) is None
    await push_state.record_rule_activation(mode, rule, "2026-12-02")
    await push_state.record_rule_activation(mode, rule, "2026-12-09")
    assert push_state.get_rule_activation(mode, rule) == "2026-12-02"

    position = push_state.EnginePosition(
        symbol="NVDA",
        channel=push_state.CHANNEL_CH1,
        stage=1,
        shares=10.0,
        avg_cost=85.0,
        capital_pct=2.0,
        breakout_wall=None,
        opened_trade_date="2026-11-02",
    )
    await push_state.upsert_engine_position(1, mode, position)
    assert await push_state.set_ema21_reminder(1, mode, "nvda", "2026-12-01") == 1
    assert await push_state.set_ema21_exempt_through(1, mode, "nvda", "2026-12-02") == 1
    await push_state.upsert_engine_position(1, mode, position)
    (stored,) = push_state.get_engine_positions(1, mode)
    assert stored.ema21_reminder_streak_start == "2026-12-01"
    assert stored.ema21_exempt_through == "2026-12-02"
