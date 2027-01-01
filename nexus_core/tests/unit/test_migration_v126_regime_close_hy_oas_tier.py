"""v126 regime_close_daily 新增 hy_oas_tier 遷移測試。"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from database import core
from database.migrations import v126_add_regime_close_hy_oas_tier as mig
from database.regime_close_daily import load_regime_closes, save_regime_close
from market_analysis.regime_allocation import RegimeClose


def _run_up_to(path: str, max_version: int) -> int:
    subset = [m for m in core.MIGRATIONS if m["version"] <= max_version]
    with patch("config.DB_NAME", path), patch.object(core, "MIGRATIONS", subset):
        core.run_migrations()
    conn = sqlite3.connect(path)
    try:
        top = conn.execute("SELECT MAX(version) FROM schema_versions").fetchone()[0]
    finally:
        conn.close()
    return int(top)


def test_v126_metadata_and_registered() -> None:
    assert mig.version == 126
    assert mig.description
    assert 126 in [m["version"] for m in core.get_migrations()]


@pytest.mark.slow
def test_v126_upgrade_from_v125_keeps_rows_with_null_tier(tmp_path: Path) -> None:
    path = str(tmp_path / "upgrade.db")
    assert _run_up_to(path, 125) == 125
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO regime_close_daily (trade_date, regime, spx_buffer_pct) "
            "VALUES ('2026-12-01', 'A', 1.5)"
        )
        conn.commit()
    finally:
        conn.close()

    assert _run_up_to(path, 126) == 126

    with patch(
        "database.regime_close_daily.get_read_connection",
        side_effect=lambda: sqlite3.connect(path),
    ):
        rows = load_regime_closes(until=date(2026, 12, 31), limit=10)
    assert rows == [RegimeClose(date(2026, 12, 1), "A", 1.5, None, None, None)]


@pytest.fixture
def clean_table(db_conn: Any) -> Any:
    db_conn.execute("DELETE FROM regime_close_daily")
    db_conn.commit()
    yield db_conn


@pytest.mark.parametrize(
    "tier,stored", [("CAUTION", "CAUTION"), ("BOGUS", None), (None, None)]
)
async def test_tier_round_trip(
    clean_table: Any, tier: str | None, stored: str | None
) -> None:
    day = date(2026, 12, 1)
    await save_regime_close(RegimeClose(day, "A", 1.0, 15.0, 0.9, tier))
    assert load_regime_closes(until=day, limit=1)[0].hy_oas_tier == stored


def test_corrupt_tier_raises(clean_table: Any) -> None:
    clean_table.execute(
        "INSERT INTO regime_close_daily (trade_date, regime, hy_oas_tier) "
        "VALUES ('2026-12-01', 'A', 'GREEN')"
    )
    clean_table.commit()
    with pytest.raises(ValueError):
        load_regime_closes(until=date(2026, 12, 1), limit=1)
