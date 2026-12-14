from typing import Generator
import os
import tempfile

import pytest

import database


@pytest.fixture(autouse=True)
def _isolated_db(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """每個測試使用獨立的暫存 SQLite 檔案，避免互相污染或污染真實快取檔。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    monkeypatch.setattr(database, "DB_PATH", path)
    database.init_db()
    yield
    try:
        os.remove(path)
    except OSError:
        pass


def test_tracked_symbols_upsert_and_get() -> None:
    database.upsert_tracked_symbols(["aapl", "TSLA", "aapl"])
    symbols = database.get_tracked_symbols()
    assert symbols == ["AAPL", "TSLA"]


def test_tracked_symbols_upsert_empty_is_noop() -> None:
    database.upsert_tracked_symbols([])
    assert database.get_tracked_symbols() == []


def test_priority_symbols_partition() -> None:
    database.upsert_tracked_symbols(["AAPL", "TSLA"], priority_symbols=["NVDA"])
    assert database.get_priority_symbols() == ["NVDA"]
    assert database.get_non_priority_symbols() == ["AAPL", "TSLA"]
    assert database.get_tracked_symbols() == ["AAPL", "NVDA", "TSLA"]


def test_priority_symbols_do_not_need_to_be_in_symbols_list() -> None:
    """實際持倉標的可能沒有被加入任何使用者的自選清單，仍應被追蹤並標記為 priority。"""
    database.upsert_tracked_symbols([], priority_symbols=["NVDA"])
    assert database.get_tracked_symbols() == ["NVDA"]
    assert database.get_priority_symbols() == ["NVDA"]
    assert database.get_non_priority_symbols() == []


def test_priority_flag_is_cleared_when_no_longer_priority() -> None:
    database.upsert_tracked_symbols(["AAPL"], priority_symbols=["AAPL"])
    assert database.get_priority_symbols() == ["AAPL"]

    # 使用者已出清 AAPL 持倉，下一次同步不再帶入 priority_symbols
    database.upsert_tracked_symbols(["AAPL"], priority_symbols=[])
    assert database.get_priority_symbols() == []
    assert database.get_non_priority_symbols() == ["AAPL"]


def test_init_db_migrates_pre_existing_table_without_is_priority_column() -> None:
    """模擬 is_priority 欄位加入前建立的舊版 DB 檔案，確認 init_db() 會用
    ALTER TABLE 補齊欄位而不報錯，且既有資料不會遺失。"""
    conn = database._get_connection()
    try:
        conn.execute("DROP TABLE tracked_symbols")
        conn.execute(
            "CREATE TABLE tracked_symbols ("
            "symbol TEXT PRIMARY KEY, "
            "last_synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.execute("INSERT INTO tracked_symbols (symbol) VALUES ('AAPL')")
        conn.commit()
    finally:
        conn.close()

    database.init_db()

    assert database.get_tracked_symbols() == ["AAPL"]
    assert database.get_priority_symbols() == []
    assert database.get_non_priority_symbols() == ["AAPL"]


def test_prune_stale_symbols_removes_old_rows() -> None:
    database.upsert_tracked_symbols(["AAPL"])
    conn = database._get_connection()
    try:
        conn.execute(
            "UPDATE tracked_symbols SET last_synced_at = datetime('now', '-72 hours') WHERE symbol = 'AAPL'"
        )
        conn.commit()
    finally:
        conn.close()

    removed = database.prune_stale_symbols(older_than_hours=48)
    assert removed == 1
    assert database.get_tracked_symbols() == []


def test_gex_snapshot_roundtrip() -> None:
    assert database.get_gex_snapshot("AAPL") is None

    database.save_gex_snapshot(
        "aapl",
        spot=230.5,
        net_gex=1234.5,
        call_wall=240.0,
        put_wall=220.0,
        gex_profile={"220.0": 500.0, "240.0": -300.0},
    )
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["symbol"] == "AAPL"
    assert row["spot"] == 230.5
    assert row["call_wall"] == 240.0
    assert row["gex_profile"] == {"220.0": 500.0, "240.0": -300.0}
    assert row["updated_at"] is not None


def test_gex_snapshot_expiry_roundtrip() -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {}, "2026-11-20")
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["expiry"] == "2026-11-20"
    # 之後的輪詢 expiry 為 None 時，upsert 會覆寫為 NULL
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {}, None)
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["expiry"] is None


def test_gex_snapshot_expiry_migration_preserves_rows() -> None:
    """舊版 gex_snapshot（無 expiry 欄位）經 init_db() 就地補欄位且不遺失資料。"""
    conn = database._get_connection()
    try:
        conn.execute("DROP TABLE gex_snapshot")
        conn.execute(
            "CREATE TABLE gex_snapshot ("
            "symbol TEXT PRIMARY KEY, spot REAL, net_gex REAL, call_wall REAL, "
            "put_wall REAL, gex_profile_json TEXT, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO gex_snapshot (symbol, spot, net_gex, call_wall, put_wall, "
            "gex_profile_json) VALUES ('AAPL', 100.0, 1.0, 110.0, 90.0, '{}')"
        )
        conn.commit()
    finally:
        conn.close()

    database.init_db()

    conn = database._get_connection()
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(gex_snapshot)")}
    finally:
        conn.close()
    assert "expiry" in cols
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["call_wall"] == 110.0
    assert row["expiry"] is None


def test_gex_snapshot_upsert_overwrites() -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {})
    database.save_gex_snapshot("AAPL", 200.0, 2.0, 210.0, 190.0, {})
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["spot"] == 200.0
    assert row["put_wall"] == 190.0


def test_option_chain_snapshot_roundtrip() -> None:
    assert database.get_option_chain_snapshot("AAPL") is None

    calls = [{"strike": 230.0, "openInterest": 100}]
    puts = [{"strike": 220.0, "openInterest": 50}]
    database.save_option_chain_snapshot("aapl", "2026-09-18", calls, puts)

    row = database.get_option_chain_snapshot("AAPL")
    assert row is not None
    assert row["expiry"] == "2026-09-18"
    assert row["calls"] == calls
    assert row["puts"] == puts

    row_by_expiry = database.get_option_chain_snapshot("AAPL", "2026-09-18")
    assert row_by_expiry is not None
    assert row_by_expiry["expiry"] == "2026-09-18"

    assert database.get_option_chain_snapshot("AAPL", "1999-01-01") is None


def test_option_chain_snapshot_latest_when_multiple_expiries() -> None:
    # CURRENT_TIMESTAMP 為秒級精度，測試中手動錯開 updated_at 以確保排序決定性，
    # 避免同一秒內兩次寫入造成排序不穩定 (實際生產環境同一標的的兩筆快照
    # 通常相隔數小時甚至數天，不會有這個問題)。
    database.save_option_chain_snapshot("AAPL", "2026-09-18", [], [])
    conn = database._get_connection()
    try:
        conn.execute(
            "UPDATE option_chain_snapshot SET updated_at = datetime('now', '-1 hour') "
            "WHERE symbol = 'AAPL' AND expiry = '2026-09-18'"
        )
        conn.commit()
    finally:
        conn.close()
    database.save_option_chain_snapshot("AAPL", "2026-09-25", [{"strike": 1.0}], [])

    row = database.get_option_chain_snapshot("AAPL")
    assert row is not None
    assert row["expiry"] == "2026-09-25"


def test_gex_history_keeps_first_snapshot_per_15m_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone

    moments = iter(
        [
            datetime(2026, 3, 2, 15, 1, tzinfo=timezone.utc),
            datetime(2026, 3, 2, 15, 14, tzinfo=timezone.utc),  # 同桶，忽略
            datetime(2026, 3, 2, 15, 16, tzinfo=timezone.utc),  # 新桶
        ]
    )
    real_bucket = database.gex_history_bucket
    monkeypatch.setattr(
        database, "gex_history_bucket", lambda now=None: real_bucket(next(moments))
    )
    profile = {"50": 1.0, "100": 2.0, "101": -3.0, "200": 9.0}
    database.save_gex_snapshot("aapl", 100.0, -1.0, 110.0, 95.0, profile)
    database.save_gex_snapshot("AAPL", 101.0, -2.0, 110.0, 95.0, profile)
    database.save_gex_snapshot("AAPL", 102.0, -3.0, 110.0, 95.0, profile)

    rows = database.get_gex_history("AAPL")
    assert [r["bucket_ts"] for r in rows] == [
        "2026-03-02T15:00:00Z",
        "2026-03-02T15:15:00Z",
    ]
    assert rows[0]["spot"] == 100.0  # 第一筆勝出
    # ±25% 履約價裁切：50 與 200 被剔除
    assert rows[0]["gex_profile"] == {"100": 2.0, "101": -3.0}
    # 最新快照表仍為 upsert
    snap = database.get_gex_snapshot("AAPL")
    assert snap is not None and snap["spot"] == 102.0


def test_gex_history_range_and_limit() -> None:
    import zlib

    conn = database._get_connection()
    try:
        for minute in (0, 15, 30):
            conn.execute(
                "INSERT INTO gex_snapshot_history (symbol, bucket_ts, spot, gex_profile_z) "
                "VALUES (?, ?, ?, ?)",
                ("AAPL", f"2026-03-02T15:{minute:02d}:00Z", 1.0, zlib.compress(b"{}")),
            )
        conn.commit()
    finally:
        conn.close()
    assert len(database.get_gex_history("AAPL", since="2026-03-02T15:15:00Z")) == 2
    assert len(database.get_gex_history("AAPL", until="2026-03-02T15:15:00Z")) == 1
    assert len(database.get_gex_history("AAPL", limit=1)) == 1


def test_prune_gex_history_by_retention() -> None:
    conn = database._get_connection()
    try:
        conn.execute(
            "INSERT INTO gex_snapshot_history (symbol, bucket_ts, captured_at) "
            "VALUES ('OLD', 'x', datetime('now', '-200 days'))"
        )
        conn.execute(
            "INSERT INTO gex_snapshot_history (symbol, bucket_ts) VALUES ('NEW', 'y')"
        )
        conn.commit()
    finally:
        conn.close()
    assert database.prune_gex_history(180) == 1
    assert database.get_gex_history("OLD") == []
    assert len(database.get_gex_history("NEW")) == 1


def test_gex_history_disabled_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database, "GEX_HISTORY_ENABLED", False)
    database.save_gex_snapshot("AAPL", 100.0, -1.0, 110.0, 95.0, {"100": 1.0})
    assert database.get_gex_history("AAPL") == []


def test_save_pin_noise_not_overwritten_by_gex_upsert() -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {})
    assert database.save_pin_noise("aapl", {"schema": 1}) == 1
    database.save_gex_snapshot("AAPL", 101.0, 2.0, 111.0, 91.0, {})
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["spot"] == 101.0
    assert row["pin_noise"] == {"schema": 1}


@pytest.mark.parametrize("raw", ["{bad", '{"spot": NaN}', "[1]", None])
def test_get_gex_snapshot_bad_pin_json_none(raw: str | None) -> None:
    database.save_gex_snapshot("AAPL", 100.0, 1.0, 110.0, 90.0, {})
    conn = database._get_connection()
    try:
        conn.execute("UPDATE gex_snapshot SET pin_noise_json = ?", (raw,))
        conn.commit()
    finally:
        conn.close()
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["pin_noise"] is None


def test_gex_snapshot_dte_split_roundtrip_and_none_overwrites() -> None:
    database.save_gex_snapshot(
        "AAPL", 100.0, 5.0, 105.0, 95.0, {}, None, 2.0, 3.0, record_history=False
    )
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert (row["net_gex_dte_le2"], row["net_gex_dte_gt2"]) == (2.0, 3.0)

    database.save_gex_snapshot("AAPL", 100.0, 5.0, 105.0, 95.0, {})
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["net_gex_dte_le2"] is None
    assert row["net_gex_dte_gt2"] is None


def test_gex_snapshot_record_history_false_skips_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(database, "GEX_HISTORY_ENABLED", True)
    database.save_gex_snapshot(
        "AAPL", 100.0, 5.0, 105.0, 95.0, {"100": 1.0}, record_history=False
    )
    assert database.get_gex_history("AAPL") == []
    database.save_gex_snapshot("AAPL", 100.0, 5.0, 105.0, 95.0, {"100": 1.0})
    assert len(database.get_gex_history("AAPL")) == 1


def test_gex_snapshot_dte_split_migration_preserves_rows() -> None:
    conn = database._get_connection()
    try:
        conn.executescript(
            """
            DROP TABLE gex_snapshot;
            CREATE TABLE gex_snapshot (
                symbol TEXT PRIMARY KEY,
                spot REAL,
                net_gex REAL,
                call_wall REAL,
                put_wall REAL,
                gex_profile_json TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expiry TEXT
            );
            INSERT INTO gex_snapshot (symbol, spot, gex_profile_json)
            VALUES ('AAPL', 100.0, '{}');
            """
        )
        conn.commit()
    finally:
        conn.close()

    database.init_db()
    row = database.get_gex_snapshot("AAPL")
    assert row is not None
    assert row["spot"] == 100.0
    assert row["net_gex_dte_le2"] is None
    assert row["net_gex_dte_gt2"] is None
