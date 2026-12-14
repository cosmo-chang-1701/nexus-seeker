"""
database.py

nexus_edge_scraper 的本地 SQLite 快取層。此服務原本純粹是請求驅動、無任何
持久化狀態；本模組讓 scheduler.py 能把定期輪詢到的 GEX / Option Chain
快照寫入本地磁碟，並讓 local_api.py 的新讀取端點能毫秒級回應
nexus_core 的查詢，不必每次都重新即時抓取。

刻意維持最單純的 sqlite3 + CREATE TABLE IF NOT EXISTS 寫法，不套用
nexus_core 那套 migration engine —— 這是獨立服務，維持既有的輕量單檔風格。
"""

from datetime import datetime, timezone
from typing import Any, Optional
import json
import os
import sqlite3
import zlib

DB_PATH = os.environ.get(
    "EDGE_CACHE_DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "edge_cache.db"),
)


# scheduler.py 以 MAX_CONCURRENCY 並行、每個標的兩次 asyncio.to_thread 寫入
# （GEX 快照 + Option Chain 快照），local_api.py 的讀取端點又同時在讀同一個檔。
# 這個 DB 先前完全沒有啟用 WAL，仍是 rollback-journal 模式——該模式下讀取會阻塞
# 寫入，是 `database is locked` 的典型成因。busy_timeout 與 connect(timeout=)
# 等價，這裡顯式設定以便與 nexus_core 的連線層寫法一致。
_BUSY_TIMEOUT_MS = 10_000

# GEX 快照歷史 (前向蒐集)：gex_snapshot 是 upsert、只留最新值，使 nexus_core 的
# GEX 相關門檻 (Put Wall / Gamma Flip / 次級負 GEX 節點) 完全無法回測。歷史表以
# 15 分鐘分桶、每桶只留第一筆，5 分鐘優先輪詢每標的每日最多 26 列。
GEX_HISTORY_ENABLED = os.environ.get("GEX_HISTORY_ENABLED", "true").lower() == "true"
try:
    GEX_HISTORY_RETENTION_DAYS = int(
        os.environ.get("GEX_HISTORY_RETENTION_DAYS", "180")
    )
except ValueError:
    GEX_HISTORY_RETENTION_DAYS = 180
_GEX_HISTORY_BUCKET_MINUTES = 15
# 只保留現價 ±25% 內的履約價：遠端履約價對牆體與節點判定無意義，卻佔大半體積。
_GEX_HISTORY_STRIKE_BAND = 0.25
_GEX_HISTORY_MAX_LIMIT = 500

# OI 就緒度紀錄保留天數（只為量測 OI 重置／恢復時點，不需長期保存）。
OI_READINESS_RETENTION_DAYS = 14


def gex_history_bucket(now: Optional[datetime] = None) -> str:
    """UTC 時間向下取整至 15 分鐘的 ISO 字串 (歷史表主鍵之一)。"""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    floored = moment.replace(
        minute=moment.minute - moment.minute % _GEX_HISTORY_BUCKET_MINUTES,
        second=0,
        microsecond=0,
    )
    return floored.strftime("%Y-%m-%dT%H:%M:%SZ")


def _compress_profile(gex_profile: dict[str, float], spot: float) -> bytes:
    if spot and spot > 0:
        lo = spot * (1.0 - _GEX_HISTORY_STRIKE_BAND)
        hi = spot * (1.0 + _GEX_HISTORY_STRIKE_BAND)
        trimmed: dict[str, float] = {}
        for k, v in gex_profile.items():
            try:
                if lo <= float(k) <= hi:
                    trimmed[k] = v
            except (TypeError, ValueError):
                continue
    else:
        trimmed = dict(gex_profile)
    return zlib.compress(json.dumps(trimmed, separators=(",", ":")).encode("utf-8"))


def _get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=_BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    # PRAGMA 無法參數化；數值來自模組常數並經 int() 強制轉型，非外部輸入。
    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
    conn.execute(f"PRAGMA busy_timeout={int(_BUSY_TIMEOUT_MS)};")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db() -> None:
    conn = _get_connection()
    try:
        # journal_mode 是寫在資料庫檔頭的持久設定，只需在啟動時設定一次，
        # 不必每條連線重設（見上方說明）。
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tracked_symbols (
                symbol TEXT PRIMARY KEY,
                is_priority INTEGER NOT NULL DEFAULT 0,
                last_synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS gex_snapshot (
                symbol TEXT PRIMARY KEY,
                spot REAL,
                net_gex REAL,
                call_wall REAL,
                put_wall REAL,
                gex_profile_json TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expiry TEXT,
                net_gex_dte_le2 REAL,
                net_gex_dte_gt2 REAL
            );

            CREATE TABLE IF NOT EXISTS gex_snapshot_history (
                symbol TEXT NOT NULL,
                bucket_ts TEXT NOT NULL,
                captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                spot REAL,
                net_gex REAL,
                call_wall REAL,
                put_wall REAL,
                gex_profile_z BLOB,
                PRIMARY KEY (symbol, bucket_ts)
            ) WITHOUT ROWID;

            CREATE INDEX IF NOT EXISTS idx_gex_hist_captured
                ON gex_snapshot_history(captured_at);

            -- 週預期波幅校準 (D-03)：每個交易日收盤後記錄一次各到期日
            -- (DTE 1~14) 的價平跨式。不同 DTE 推算的週 EM 互相比對，可以量測
            -- nexus_core 以 √(7/DTE) 縮放時的偏差。
            CREATE TABLE IF NOT EXISTS em_snapshot_history (
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                expiry TEXT NOT NULL,
                dte INTEGER NOT NULL,
                spot REAL NOT NULL,
                strike REAL NOT NULL,
                call_mid REAL NOT NULL,
                put_mid REAL NOT NULL,
                captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (symbol, trade_date, expiry)
            ) WITHOUT ROWID;

            CREATE INDEX IF NOT EXISTS idx_em_hist_trade_date
                ON em_snapshot_history(trade_date);

            -- OI 就緒度紀錄：Yahoo 期權鏈 openInterest>0 的列數占比，用來量測
            -- 收盤後 OI 何時重置、開盤前後何時恢復。captured_at 為 UTC。
            CREATE TABLE IF NOT EXISTS option_oi_readiness (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                symbol TEXT NOT NULL,
                expiry TEXT,
                rows INTEGER NOT NULL,
                oi_rows INTEGER NOT NULL,
                bid_rows INTEGER NOT NULL,
                volume_sum INTEGER NOT NULL,
                source TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_oi_readiness_captured
                ON option_oi_readiness(captured_at);

            CREATE TABLE IF NOT EXISTS option_chain_snapshot (
                symbol TEXT NOT NULL,
                expiry TEXT NOT NULL,
                calls_json TEXT,
                puts_json TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (symbol, expiry)
            );
            """
        )
        # 舊版 DB 檔案（is_priority 欄位加入前建立的）不會被上面的
        # CREATE TABLE IF NOT EXISTS 補上新欄位，需要額外用 ALTER TABLE 補齊，
        # 沿用本檔案一貫不套用 migration engine 的輕量風格。
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(tracked_symbols)")
        }
        if "is_priority" not in existing_cols:
            conn.execute(
                "ALTER TABLE tracked_symbols ADD COLUMN is_priority INTEGER NOT NULL DEFAULT 0"
            )
        # gex_snapshot 後補的 expiry 欄位（最常見到期日）。為 NULL 的情況：舊列（下次輪詢前）、
        # 抓取或解析失敗的 FALLBACK_GEX、無法判定到期日的合約；upsert 會以 NULL 覆寫既有值。
        gex_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(gex_snapshot)")
        }
        if "expiry" not in gex_cols:
            conn.execute("ALTER TABLE gex_snapshot ADD COLUMN expiry TEXT")
        # Net GEX 依 DTE 拆分；NULL 代表缺值（舊列或未提供），不得視為 0。
        if "net_gex_dte_le2" not in gex_cols:
            conn.execute("ALTER TABLE gex_snapshot ADD COLUMN net_gex_dte_le2 REAL")
        if "net_gex_dte_gt2" not in gex_cols:
            conn.execute("ALTER TABLE gex_snapshot ADD COLUMN net_gex_dte_gt2 REAL")
        # 週選釘住雜訊 (pin_noise.py)：由獨立 UPDATE 寫入，save_gex_snapshot 的
        # upsert 不覆寫本欄。
        if "pin_noise_json" not in gex_cols:
            conn.execute("ALTER TABLE gex_snapshot ADD COLUMN pin_noise_json TEXT")
        conn.commit()
    finally:
        conn.close()


def upsert_tracked_symbols(
    symbols: list[str], priority_symbols: Optional[list[str]] = None
) -> None:
    """由 nexus_core 於每次心跳前 best-effort 同步過來的自選標的清單，以及
    應優先每輪必抓、不受批次輪替影響的持倉標的（priority_symbols，可能包含
    未列在一般自選清單中的標的，例如未加入 watchlist 的持倉）。

    每次呼叫都會用傳入的 priority_symbols 覆寫既有標記，讓已出清的持倉
    正確降級回一般批次輪替，不會殘留過期的優先旗標。"""
    priority_clean = {s.upper() for s in (priority_symbols or []) if s}
    clean = {s.upper() for s in symbols if s} | priority_clean
    if not clean:
        return
    conn = _get_connection()
    try:
        conn.executemany(
            """
            INSERT INTO tracked_symbols (symbol, is_priority, last_synced_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(symbol) DO UPDATE SET
                is_priority = excluded.is_priority,
                last_synced_at = CURRENT_TIMESTAMP
            """,
            [(s, 1 if s in priority_clean else 0) for s in clean],
        )
        conn.commit()
    finally:
        conn.close()


def get_tracked_symbols() -> list[str]:
    conn = _get_connection()
    try:
        cursor = conn.execute("SELECT symbol FROM tracked_symbols ORDER BY symbol")
        return [row["symbol"] for row in cursor.fetchall()]
    finally:
        conn.close()


def get_priority_symbols() -> list[str]:
    """取得每輪必抓、不受批次輪替影響的持倉標的清單。"""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT symbol FROM tracked_symbols WHERE is_priority = 1 ORDER BY symbol"
        )
        return [row["symbol"] for row in cursor.fetchall()]
    finally:
        conn.close()


def get_non_priority_symbols() -> list[str]:
    """取得走一般批次輪替的標的清單（與 get_priority_symbols() 互斥分割）。"""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT symbol FROM tracked_symbols WHERE is_priority = 0 ORDER BY symbol"
        )
        return [row["symbol"] for row in cursor.fetchall()]
    finally:
        conn.close()


def prune_stale_symbols(older_than_hours: int = 48) -> int:
    """清除超過 `older_than_hours` 未被 nexus_core 同步過的追蹤標的，
    避免排程的輪詢清單無限成長。"""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM tracked_symbols WHERE last_synced_at < datetime('now', ?)",
            (f"-{older_than_hours} hours",),
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def save_gex_snapshot(
    symbol: str,
    spot: float,
    net_gex: float,
    call_wall: float,
    put_wall: float,
    gex_profile: dict[str, float],
    expiry: Optional[str] = None,
    net_gex_dte_le2: Optional[float] = None,
    net_gex_dte_gt2: Optional[float] = None,
    record_history: bool = True,
) -> None:
    """upsert 最新快照；record_history=False 時不寫歷史表（收盤後抓取用，
    歷史表只收盤中資料）。"""
    conn = _get_connection()
    try:
        conn.execute(
            """
            INSERT INTO gex_snapshot (symbol, spot, net_gex, call_wall, put_wall, gex_profile_json, expiry, net_gex_dte_le2, net_gex_dte_gt2, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(symbol) DO UPDATE SET
                spot = excluded.spot,
                net_gex = excluded.net_gex,
                call_wall = excluded.call_wall,
                put_wall = excluded.put_wall,
                gex_profile_json = excluded.gex_profile_json,
                expiry = excluded.expiry,
                net_gex_dte_le2 = excluded.net_gex_dte_le2,
                net_gex_dte_gt2 = excluded.net_gex_dte_gt2,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                symbol.upper(),
                spot,
                net_gex,
                call_wall,
                put_wall,
                json.dumps(gex_profile),
                expiry,
                net_gex_dte_le2,
                net_gex_dte_gt2,
            ),
        )
        if GEX_HISTORY_ENABLED and record_history:
            # 同一交易內寫入歷史；同一 15 分鐘桶只保留第一筆 (INSERT OR IGNORE)。
            conn.execute(
                """
                INSERT OR IGNORE INTO gex_snapshot_history
                    (symbol, bucket_ts, spot, net_gex, call_wall, put_wall, gex_profile_z)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    symbol.upper(),
                    gex_history_bucket(),
                    spot,
                    net_gex,
                    call_wall,
                    put_wall,
                    _compress_profile(gex_profile, spot),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def save_pin_noise(symbol: str, payload: Optional[dict[str, Any]]) -> int:
    """更新既有 GEX 快照列的 pin_noise；回傳更新列數（無快照列時為 0）。"""
    encoded = None if payload is None else json.dumps(payload, allow_nan=False)
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "UPDATE gex_snapshot SET pin_noise_json = ? WHERE symbol = ?",
            (encoded, symbol.upper()),
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"非有限值: {value}")


def _parse_pin_noise(raw: Optional[str]) -> Optional[dict[str, Any]]:
    if not raw:
        return None
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def get_gex_history(
    symbol: str,
    since: Optional[str] = None,
    until: Optional[str] = None,
    limit: int = _GEX_HISTORY_MAX_LIMIT,
) -> list[dict[str, Any]]:
    """依 bucket_ts 升冪讀取歷史快照 (since 含、until 不含)，limit 上限 500。"""
    limit = max(1, min(int(limit), _GEX_HISTORY_MAX_LIMIT))
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            SELECT * FROM gex_snapshot_history
            WHERE symbol = ?
              AND (? IS NULL OR bucket_ts >= ?)
              AND (? IS NULL OR bucket_ts < ?)
            ORDER BY bucket_ts ASC LIMIT ?
            """,
            (symbol.upper(), since, since, until, until, limit),
        )
        rows: list[dict[str, Any]] = []
        for row in cursor.fetchall():
            data = dict(row)
            blob = data.pop("gex_profile_z", None)
            try:
                data["gex_profile"] = (
                    json.loads(zlib.decompress(blob).decode("utf-8")) if blob else {}
                )
            except (zlib.error, ValueError):
                data["gex_profile"] = {}
            rows.append(data)
        return rows
    finally:
        conn.close()


def prune_gex_history(retention_days: int = GEX_HISTORY_RETENTION_DAYS) -> int:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM gex_snapshot_history WHERE captured_at < datetime('now', ?)",
            (f"-{int(retention_days)} days",),
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def list_history_symbols() -> list[str]:
    """有 GEX 快照歷史或 EM 快照歷史的標的 (離線校準工具用來決定要讀哪些標的)。"""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            SELECT symbol FROM gex_snapshot_history
            UNION
            SELECT symbol FROM em_snapshot_history
            ORDER BY symbol
            """
        )
        return [row[0] for row in cursor.fetchall()]
    finally:
        conn.close()


def save_em_snapshot(trade_date: str, rows: list[dict[str, Any]]) -> int:
    """寫入一個交易日的 EM 快照；同一 (symbol, trade_date, expiry) 只保留第一筆。

    `rows` 每筆需含 symbol / expiry / dte / spot / strike / call_mid / put_mid。
    """
    if not rows:
        return 0
    conn = _get_connection()
    try:
        cursor = conn.executemany(
            """
            INSERT OR IGNORE INTO em_snapshot_history
                (symbol, trade_date, expiry, dte, spot, strike, call_mid, put_mid)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    str(r["symbol"]).upper(),
                    trade_date,
                    str(r["expiry"]),
                    int(r["dte"]),
                    float(r["spot"]),
                    float(r["strike"]),
                    float(r["call_mid"]),
                    float(r["put_mid"]),
                )
                for r in rows
            ],
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def has_em_snapshot(trade_date: str) -> bool:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT 1 FROM em_snapshot_history WHERE trade_date = ? LIMIT 1",
            (trade_date,),
        )
        return cursor.fetchone() is not None
    finally:
        conn.close()


def get_em_history(
    symbol: str,
    since: Optional[str] = None,
    until: Optional[str] = None,
    limit: int = _GEX_HISTORY_MAX_LIMIT,
) -> list[dict[str, Any]]:
    """依 (trade_date, expiry) 升冪讀取 EM 快照 (since 含、until 不含，比較 trade_date)。"""
    limit = max(1, min(int(limit), _GEX_HISTORY_MAX_LIMIT))
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            SELECT symbol, trade_date, expiry, dte, spot, strike, call_mid, put_mid
            FROM em_snapshot_history
            WHERE symbol = ?
              AND (? IS NULL OR trade_date >= ?)
              AND (? IS NULL OR trade_date < ?)
            ORDER BY trade_date ASC, expiry ASC LIMIT ?
            """,
            (symbol.upper(), since, since, until, until, limit),
        )
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def prune_em_history(retention_days: int = GEX_HISTORY_RETENTION_DAYS) -> int:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM em_snapshot_history WHERE captured_at < datetime('now', ?)",
            (f"-{int(retention_days)} days",),
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def save_oi_readiness(
    symbol: str,
    expiry: Optional[str],
    rows: int,
    oi_rows: int,
    bid_rows: int,
    volume_sum: int,
    source: str,
    captured_at: Optional[str] = None,
) -> None:
    """寫入一筆 OI 就緒度紀錄。captured_at 為 UTC 'YYYY-MM-DD HH:MM:SS'，
    省略時用資料庫當下時間。"""
    conn = _get_connection()
    try:
        conn.execute(
            """
            INSERT INTO option_oi_readiness
                (captured_at, symbol, expiry, rows, oi_rows, bid_rows, volume_sum, source)
            VALUES (COALESCE(?, CURRENT_TIMESTAMP), ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                captured_at,
                symbol.upper(),
                expiry,
                int(rows),
                int(oi_rows),
                int(bid_rows),
                int(volume_sum),
                source,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def get_oi_readiness(days: int = 7) -> list[dict[str, Any]]:
    """依時間升冪讀取最近 days 天的 OI 就緒度紀錄。"""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            SELECT captured_at, symbol, expiry, rows, oi_rows, bid_rows,
                   volume_sum, source
            FROM option_oi_readiness
            WHERE captured_at >= datetime('now', ?)
            ORDER BY captured_at ASC, id ASC
            """,
            (f"-{int(days)} days",),
        )
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def prune_oi_readiness(retention_days: int = OI_READINESS_RETENTION_DAYS) -> int:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM option_oi_readiness WHERE captured_at < datetime('now', ?)",
            (f"-{int(retention_days)} days",),
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def get_gex_snapshot(symbol: str) -> Optional[dict[str, Any]]:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT * FROM gex_snapshot WHERE symbol = ?", (symbol.upper(),)
        )
        row = cursor.fetchone()
        if not row:
            return None
        data = dict(row)
        data["gex_profile"] = json.loads(data.pop("gex_profile_json") or "{}")
        data["pin_noise"] = _parse_pin_noise(data.pop("pin_noise_json", None))
        return data
    finally:
        conn.close()


def save_option_chain_snapshot(
    symbol: str,
    expiry: str,
    calls: list[dict[str, Any]],
    puts: list[dict[str, Any]],
) -> None:
    conn = _get_connection()
    try:
        conn.execute(
            """
            INSERT INTO option_chain_snapshot (symbol, expiry, calls_json, puts_json, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(symbol, expiry) DO UPDATE SET
                calls_json = excluded.calls_json,
                puts_json = excluded.puts_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (symbol.upper(), expiry, json.dumps(calls), json.dumps(puts)),
        )
        conn.commit()
    finally:
        conn.close()


def get_option_chain_snapshot(
    symbol: str, expiry: Optional[str] = None
) -> Optional[dict[str, Any]]:
    conn = _get_connection()
    try:
        if expiry:
            cursor = conn.execute(
                "SELECT * FROM option_chain_snapshot WHERE symbol = ? AND expiry = ?",
                (symbol.upper(), expiry),
            )
        else:
            cursor = conn.execute(
                "SELECT * FROM option_chain_snapshot WHERE symbol = ? ORDER BY updated_at DESC LIMIT 1",
                (symbol.upper(),),
            )
        row = cursor.fetchone()
        if not row:
            return None
        data = dict(row)
        data["calls"] = json.loads(data.pop("calls_json") or "[]")
        data["puts"] = json.loads(data.pop("puts_json") or "[]")
        return data
    finally:
        conn.close()
