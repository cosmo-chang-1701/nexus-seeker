"""regime_close_daily（每日收盤體制紀錄）的讀寫。"""

from __future__ import annotations

import math
from datetime import date
from typing import Optional

from database.connection import execute_write_async, get_read_connection
from market_analysis.hy_oas_throttle import HY_OAS_TIERS
from market_analysis.regime_allocation import RegimeClose, RegimeName

_REGIMES: tuple[RegimeName, ...] = ("A", "B", "C", "UNKNOWN")


def _sanitize_float(value: Optional[float]) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _parse_date(raw: object) -> date:
    if not isinstance(raw, str):
        raise ValueError(f"trade_date 值異常: {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"trade_date 日期格式異常: {raw!r}") from exc


def _parse_regime(raw: object) -> RegimeName:
    for regime in _REGIMES:
        if raw == regime:
            return regime
    raise ValueError(f"regime 值異常: {raw!r}")


def _parse_optional_finite_float(raw: object, field_name: str) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"{field_name} 非有限數值: {raw!r}")
    return val


def _parse_optional_tier(raw: object) -> Optional[str]:
    if raw is None:
        return None
    for tier in HY_OAS_TIERS:
        if raw == tier:
            return tier
    raise ValueError(f"hy_oas_tier 值異常: {raw!r}")


async def save_regime_close(close: RegimeClose) -> None:
    """寫入單日收盤體制；同日重跑僅允許 UNKNOWN 被已知體制覆寫。

    非有限數值與非既有的 HY OAS 層級存為 NULL。
    """
    await execute_write_async(
        "INSERT INTO regime_close_daily "
        "(trade_date, regime, spx_buffer_pct, vix, vts_ratio, hy_oas_tier) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(trade_date) DO UPDATE SET "
        "regime = excluded.regime, spx_buffer_pct = excluded.spx_buffer_pct, "
        "vix = excluded.vix, vts_ratio = excluded.vts_ratio, "
        "hy_oas_tier = excluded.hy_oas_tier, "
        "recorded_at = CURRENT_TIMESTAMP "
        "WHERE regime_close_daily.regime = 'UNKNOWN' "
        "AND excluded.regime <> 'UNKNOWN'",
        (
            close.trade_date.isoformat(),
            close.regime,
            _sanitize_float(close.spx_buffer_pct),
            _sanitize_float(close.vix),
            _sanitize_float(close.vts_ratio),
            close.hy_oas_tier if close.hy_oas_tier in HY_OAS_TIERS else None,
        ),
    )


def load_regime_closes(*, until: date, limit: int) -> list[RegimeClose]:
    """讀取 `until`（含）以前最新的 `limit` 列，依日期遞增排列。

    DB 例外直接拋出；日期、體制或數值毀損拋出 ValueError。
    """
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT trade_date, regime, spx_buffer_pct, vix, vts_ratio, hy_oas_tier "
            "FROM regime_close_daily WHERE trade_date <= ? "
            "ORDER BY trade_date DESC LIMIT ?",
            # SQLite 的負數 LIMIT 代表不限筆數
            (until.isoformat(), max(0, limit)),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    return [
        RegimeClose(
            trade_date=_parse_date(trade_date),
            regime=_parse_regime(regime),
            spx_buffer_pct=_parse_optional_finite_float(
                spx_buffer_pct, "spx_buffer_pct"
            ),
            vix=_parse_optional_finite_float(vix, "vix"),
            vts_ratio=_parse_optional_finite_float(vts_ratio, "vts_ratio"),
            hy_oas_tier=_parse_optional_tier(hy_oas_tier),
        )
        for trade_date, regime, spx_buffer_pct, vix, vts_ratio, hy_oas_tier in reversed(
            rows
        )
    ]
