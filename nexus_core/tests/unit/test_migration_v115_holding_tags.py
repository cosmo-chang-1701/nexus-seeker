"""單元測試：v115 遷移（assets.buy_and_hold 與 position_tier 欄位）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import config
from database import core
from database.migrations import v115_add_holding_tags as mig

_CHANNELS = ("CH1", "STAGE0", "RS_LEADER", "CH4")
_EXPECTED_TIERS = {
    "CH1": "TIER1_ATTACK",
    "STAGE0": "STAGE0_A",
    "RS_LEADER": "TIER1_ATTACK",
    "CH4": "TIER1_ATTACK",
}


def _seed_v114(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO assets (user_id, symbol, context_type, metadata) "
        "VALUES (1, 'NVDA', 'HOLDING', '{\"quantity\": 3}')"
    )
    for channel in _CHANNELS:
        conn.execute(
            "INSERT INTO push_engine_positions (user_id, mode, symbol, channel) "
            "VALUES (1, 'DRY_RUN', ?, ?)",
            (channel, channel),
        )
        conn.execute(
            "INSERT INTO push_engine_entry_cards "
            "(user_id, mode, symbol, channel, stage, sent_trade_date) "
            "VALUES (1, 'DRY_RUN', 'NVDA', ?, 0, '2026-12-01')",
            (channel,),
        )
    conn.commit()


def _tiers(conn: sqlite3.Connection) -> list[dict[str, str]]:
    positions = conn.execute(
        "SELECT channel, position_tier FROM push_engine_positions"
    ).fetchall()
    cards = conn.execute(
        "SELECT channel, position_tier FROM push_engine_entry_cards"
    ).fetchall()
    return [dict(positions), dict(cards)]


def test_v115_metadata_and_registered() -> None:
    assert mig.version == 115
    assert mig.description
    assert mig.sql == ""
    assert 115 in [m["version"] for m in core.get_migrations()]


def test_upgrade_from_v114_keeps_rows_backfills_and_reruns(tmp_path: Path) -> None:
    db_path = str(tmp_path / "upgrade.db")
    before = [m for m in core.get_migrations() if m["version"] <= 114]
    with patch.object(config, "DB_NAME", db_path):
        with patch.object(core, "MIGRATIONS", before):
            core.run_migrations()
        conn = sqlite3.connect(db_path)
        try:
            _seed_v114(conn)
            core.run_migrations()

            assert conn.execute(
                "SELECT MAX(version) FROM schema_versions"
            ).fetchone() == (123,)
            assert conn.execute(
                "SELECT symbol, metadata, buy_and_hold FROM assets"
            ).fetchall() == [("NVDA", '{"quantity": 3}', 0)]
            assert _tiers(conn) == [_EXPECTED_TIERS, _EXPECTED_TIERS]

            mig.migrate_data(conn)
            conn.commit()
            assert _tiers(conn) == [_EXPECTED_TIERS, _EXPECTED_TIERS]
        finally:
            conn.close()
