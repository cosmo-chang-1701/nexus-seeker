"""local_api：watchlist 同步、背景排程快取讀取端點、以及系統健康檢查。"""

from datetime import datetime, timezone
from typing import Any
import asyncio
import logging
import os

import psutil
from fastapi import APIRouter
from pydantic import BaseModel

import database

logger = logging.getLogger(__name__)

router = APIRouter()


class WatchlistSyncRequest(BaseModel):
    symbols: list[str]
    priority_symbols: list[str] = []


def _row_age_seconds(updated_at: str | None) -> float | None:
    if not updated_at:
        return None
    try:
        updated_dt = datetime.strptime(updated_at, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
        return (datetime.now(timezone.utc) - updated_dt).total_seconds()
    except Exception:
        return None


@router.post("/api/v1/watchlist/sync")
async def sync_watchlist_symbols(payload: WatchlistSyncRequest) -> dict[str, Any]:
    """nexus_core 於每次心跳前 best-effort 呼叫，同步目前全體使用者去重後的
    自選標的清單，以及應優先每輪必抓的持倉標的（priority_symbols），讓背景
    排程 (scheduler.py) 知道該輪詢哪些標的、以及哪些標的不受批次輪替影響。"""
    try:
        await asyncio.to_thread(
            database.upsert_tracked_symbols,
            payload.symbols,
            payload.priority_symbols,
        )
        return {
            "status": "success",
            "data": {
                "synced": len(payload.symbols),
                "priority_synced": len(payload.priority_symbols),
            },
        }
    except Exception as e:
        logger.warning(f"同步 watchlist 標的清單失敗: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/v1/cache/gex/{symbol}")
async def get_cached_gex(symbol: str) -> dict[str, Any]:
    """讀取背景排程寫入的 GEX 快照(毫秒級 SQLite 讀取，不觸發即時抓取)。"""
    try:
        row = await asyncio.to_thread(database.get_gex_snapshot, symbol)
        if not row:
            return {"status": "error", "message": "not_found"}
        return {
            "status": "success",
            "data": {
                "spot": row.get("spot", 0.0),
                "net_gex": row.get("net_gex", 0.0),
                "net_gex_dte_le2": row.get("net_gex_dte_le2"),
                "net_gex_dte_gt2": row.get("net_gex_dte_gt2"),
                "call_wall": row.get("call_wall", 0.0),
                "put_wall": row.get("put_wall", 0.0),
                "gex_profile": row.get("gex_profile", {}),
                "expiry": row.get("expiry"),
                "pin_noise": row.get("pin_noise"),
            },
            "age_seconds": _row_age_seconds(row.get("updated_at")),
        }
    except Exception as e:
        logger.warning(f"[{symbol}] 讀取 GEX 快取失敗: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/v1/cache/gex/history/{symbol}")
async def get_cached_gex_history(
    symbol: str,
    since: str | None = None,
    until: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """讀取 GEX 快照歷史 (15 分鐘分桶)，供 nexus_core 離線校準工具使用。

    分頁：以回傳最後一筆的 bucket_ts 之後作為下一頁的 since。
    """
    try:
        rows = await asyncio.to_thread(
            database.get_gex_history, symbol, since, until, limit
        )
        next_since = None
        if rows and len(rows) >= max(1, min(limit, 500)):
            next_since = rows[-1]["bucket_ts"] + "~"  # 字典序緊接於最後一筆之後
        return {"status": "success", "data": rows, "next_since": next_since}
    except Exception as e:
        logger.warning(f"[{symbol}] 讀取 GEX 快照歷史失敗: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/v1/cache/history/symbols")
async def get_history_symbols() -> dict[str, Any]:
    """列出有 GEX 或 EM 快照歷史的標的，供 nexus_core 離線校準工具決定讀取範圍。"""
    try:
        symbols = await asyncio.to_thread(database.list_history_symbols)
        return {"status": "success", "data": symbols}
    except Exception as e:
        logger.warning(f"讀取歷史標的清單失敗: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/v1/cache/em/history/{symbol}")
async def get_cached_em_history(
    symbol: str,
    since: str | None = None,
    until: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """讀取收盤後 EM 快照歷史 (每交易日 × 到期日一筆)，供 nexus_core 離線校準。

    分頁以交易日為單位：頁面滿載時丟棄最後一個交易日 (可能只讀到一部分到期日)，
    `next_since` 即為該交易日，下一頁會完整讀回。
    """
    try:
        rows = await asyncio.to_thread(
            database.get_em_history, symbol, since, until, limit
        )
        next_since = None
        if rows and len(rows) >= max(1, min(limit, 500)):
            last_date = rows[-1]["trade_date"]
            trimmed = [r for r in rows if r["trade_date"] != last_date]
            if trimmed:
                rows = trimmed
                next_since = last_date
        return {"status": "success", "data": rows, "next_since": next_since}
    except Exception as e:
        logger.warning(f"[{symbol}] 讀取 EM 快照歷史失敗: {e}")
        return {"status": "error", "message": str(e)}


_OI_READY_THRESHOLD = 0.10


def _oi_share(rows: int, oi_rows: int) -> float | None:
    return round(oi_rows / rows, 3) if rows else None


def build_oi_readiness_report(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把 UTC 紀錄轉成美東時間的 rows 與 (美東日期, 標的) 摘要。"""
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    rows_out: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
    for rec in records:
        try:
            dt = datetime.strptime(rec["captured_at"], "%Y-%m-%d %H:%M:%S")
        except (KeyError, TypeError, ValueError):
            continue
        et = dt.replace(tzinfo=timezone.utc).astimezone(ny)
        share = _oi_share(int(rec["rows"]), int(rec["oi_rows"]))
        out = {
            **rec,
            "captured_at_et": et.replace(tzinfo=None).isoformat(),
            "oi_share": share,
        }
        rows_out.append(out)
        groups.setdefault((et.strftime("%Y-%m-%d"), rec["symbol"]), []).append(
            (et.strftime("%H:%M"), out)
        )

    summary: list[dict[str, Any]] = []
    for (date_et, symbol), items in sorted(groups.items()):
        items.sort(key=lambda it: it[0])
        first_ready = next(
            (
                hm
                for hm, r in items
                if r["oi_share"] is not None and r["oi_share"] >= _OI_READY_THRESHOLD
            ),
            None,
        )
        first_unready = next(
            (
                hm
                for hm, r in items
                if hm >= "16:00"
                and (r["oi_share"] is None or r["oi_share"] < _OI_READY_THRESHOLD)
            ),
            None,
        )
        shares = [r["oi_share"] for _, r in items if r["oi_share"] is not None]
        summary.append(
            {
                "date_et": date_et,
                "symbol": symbol,
                "samples": len(items),
                "first_ready_et": first_ready,
                "first_unready_after_close_et": first_unready,
                "min_share": min(shares) if shares else None,
                "max_share": max(shares) if shares else None,
            }
        )
    return summary, rows_out


@router.get("/api/v1/cache/oi-readiness")
async def get_oi_readiness(days: int = 7) -> dict[str, Any]:
    """讀取 OI 就緒度紀錄（Yahoo 期權鏈 openInterest>0 列數占比）與每日摘要，
    用來判讀收盤後 OI 重置與開盤前後恢復的時點。days 夾在 1~14。"""
    days = max(1, min(int(days), 14))
    try:
        records = await asyncio.to_thread(database.get_oi_readiness, days)
        summary, rows = build_oi_readiness_report(records)
        return {
            "days": days,
            "threshold": _OI_READY_THRESHOLD,
            "summary": summary,
            "rows": rows,
        }
    except Exception as e:
        logger.warning(f"讀取 OI 就緒度失敗: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/v1/cache/options/{symbol}/chain")
async def get_cached_option_chain(
    symbol: str, expiry: str | None = None
) -> dict[str, Any]:
    """讀取背景排程寫入的 Option Chain 快照(毫秒級 SQLite 讀取)。"""
    try:
        row = await asyncio.to_thread(
            database.get_option_chain_snapshot, symbol, expiry
        )
        if not row:
            return {"status": "error", "message": "not_found"}
        return {
            "status": "success",
            "data": {
                "expiry": row.get("expiry"),
                "calls": row.get("calls", []),
                "puts": row.get("puts", []),
            },
            "age_seconds": _row_age_seconds(row.get("updated_at")),
        }
    except Exception as e:
        logger.warning(f"[{symbol}] 讀取 Option Chain 快取失敗: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/v1/health/sys")
async def sys_health() -> dict[str, Any]:
    """Return OS-level resource usage of the Edge Node"""
    import platform

    mem = psutil.virtual_memory()
    cpu_load = psutil.cpu_percent()
    disk = psutil.disk_usage("/")
    process = psutil.Process(os.getpid())
    proc_mem = process.memory_info().rss / (1024 * 1024)
    swap = psutil.swap_memory()

    battery = psutil.sensors_battery()
    battery_data = None
    if battery is not None:
        battery_data = {
            "percent": round(battery.percent, 1),
            "power_plugged": battery.power_plugged,
            "secsleft": battery.secsleft,
        }

    return {
        "os_system": platform.system(),
        "os_release": platform.release(),
        "memory_percent": mem.percent,
        "memory_available_mb": mem.available / (1024**2),
        "cpu_percent": cpu_load,
        "process_memory_mb": proc_mem,
        "disk_percent": disk.percent,
        "disk_free_gb": disk.free / (1024**3),
        "swap_percent": swap.percent,
        "swap_total_mb": swap.total / (1024**2),
        "battery": battery_data,
    }
