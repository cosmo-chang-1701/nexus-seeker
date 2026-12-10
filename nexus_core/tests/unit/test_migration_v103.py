"""單元測試：v103 遷移（STO 物理封頂驗證狀態表與通道 4 中繼資料表）。"""

from __future__ import annotations

import sqlite3

import pytest

from database.core import get_migrations
from database.migrations import v103_add_sto_cap_and_ch4_state as mig


def test_v103_metadata() -> None:
    assert mig.version == 103
    assert mig.description
    assert "CREATE TABLE IF NOT EXISTS push_engine_sto_caps" in mig.sql
    assert "CREATE TABLE IF NOT EXISTS push_engine_ch4_meta" in mig.sql


def test_migrations_from_v090_are_contiguous() -> None:
    versions = [m["version"] for m in get_migrations() if m["version"] >= 90]
    assert versions == list(range(90, max(versions) + 1))
    assert len(versions) == len(set(versions))
    assert max(versions) == 105


def _primary_key(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM pragma_table_info(?) WHERE pk > 0 ORDER BY pk", (table,)
    ).fetchall()
    return [str(r[0]) for r in rows]


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))
    }


def test_v103_ddl_primary_keys_and_columns() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig.sql)
        assert _primary_key(conn, "push_engine_sto_caps") == [
            "mode",
            "symbol",
            "expiry",
            "strike",
            "opt_type",
        ]
        assert {
            "detected_trade_date",
            "dte_at_detection",
            "dte_bucket",
            "status",
            "sto_volume",
            "prev_day_oi",
            "post_market_is_sto",
            "next_day_oi",
            "oi_delta",
            "confirmed_trade_date",
            "unlocked_at",
            "updated_at",
        } <= _columns(conn, "push_engine_sto_caps")

        assert _primary_key(conn, "push_engine_ch4_meta") == [
            "user_id",
            "mode",
            "symbol",
        ]
        assert {
            "stop_price",
            "breakeven_locked",
            "high_price_bridge",
            "catalyst_summary",
            "updated_at",
        } <= _columns(conn, "push_engine_ch4_meta")
    finally:
        conn.close()


def test_v103_check_constraints_and_defaults() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(mig.sql)

        conn.execute(
            """
            INSERT INTO push_engine_sto_caps (
                mode, symbol, expiry, strike, detected_trade_date,
                dte_at_detection, dte_bucket, status, sto_volume, prev_day_oi
            ) VALUES (
                'DRY_RUN', 'ARM', '2026-12-24', 185.0, '2026-12-04',
                20, 'MIDTERM_TWO_STAGE', 'PROVISIONAL_CAP_WARNING', 4000, 1200
            )
            """
        )
        row = conn.execute(
            "SELECT opt_type, post_market_is_sto FROM push_engine_sto_caps"
        ).fetchone()
        assert row == ("CALL", None)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO push_engine_sto_caps (
                    mode, symbol, expiry, strike, opt_type, detected_trade_date,
                    dte_at_detection, dte_bucket, status, sto_volume, prev_day_oi
                ) VALUES (
                    'DRY_RUN', 'BAD', '2026-12-24', 100.0, 'CALL', '2026-12-04',
                    -1, 'WEEKLY_PIN_NOISE', 'WEEKLY_PIN_NOISE', 100, 100
                )
                """
            )

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO push_engine_sto_caps (
                    mode, symbol, expiry, strike, opt_type, detected_trade_date,
                    dte_at_detection, dte_bucket, status, sto_volume, prev_day_oi
                ) VALUES (
                    'DRY_RUN', 'BAD', '2026-12-24', 100.0, 'CALL', '2026-12-04',
                    5, 'INVALID_BUCKET', 'PROVISIONAL_CAP_WARNING', 100, 100
                )
                """
            )

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO push_engine_ch4_meta (
                    user_id, mode, symbol, breakeven_locked
                ) VALUES (1, 'DRY_RUN', 'NVDA', 2)
                """
            )
    finally:
        conn.close()
