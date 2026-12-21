"""hy_oas_state（HY OAS 三段式曝險節流閥單例狀態表）的讀寫。"""

from __future__ import annotations

import math
from datetime import date
from typing import Optional

from database.connection import execute_write_async, get_read_connection
from market_analysis.hy_oas_throttle import HY_OAS_TIERS, HyOasState, HyOasTier


def _parse_tier(raw: object, field_name: str) -> HyOasTier:
    for tier in HY_OAS_TIERS:
        if raw == tier:
            return tier
    raise ValueError(f"{field_name} 值異常: {raw!r}")


def _parse_optional_tier(raw: object, field_name: str) -> Optional[HyOasTier]:
    if raw is None:
        return None
    return _parse_tier(raw, field_name)


def _parse_non_negative_int(raw: object, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    return raw


def _parse_bool_int(raw: object, field_name: str) -> bool:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in (0, 1):
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    return raw == 1


def _parse_optional_date(raw: object, field_name: str) -> Optional[date]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field_name} 日期格式異常: {raw!r}") from exc


def _parse_optional_finite_float(raw: object, field_name: str) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{field_name} 值異常: {raw!r}")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"{field_name} 非有限數值: {raw!r}")
    return val


def _sanitize_float(value: Optional[float]) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def load_hy_oas_state() -> Optional[HyOasState]:
    """讀取 HY OAS 單例狀態；查無列回傳 None，資料毀損拋出 ValueError。

    DB 例外直接拋出，不得視為查無列。
    """
    conn = get_read_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT effective_tier, raw_tier, pending_tier, "
            "consecutive_breach_days, hysteresis_locked, recovery_streak_days, "
            "last_fred_date, hy_oas, hy_oas_1m, ig_oas, ig_oas_1m, "
            "hy_ig_spread, hy_ig_spread_1m, vts_ratio, reason "
            "FROM hy_oas_state WHERE id = 1"
        )
        row = cur.fetchone()
    finally:
        conn.close()

    if row is None:
        return None

    (
        effective_tier,
        raw_tier,
        pending_tier,
        consecutive_breach_days,
        hysteresis_locked,
        recovery_streak_days,
        last_fred_date,
        hy_oas,
        hy_oas_1m,
        ig_oas,
        ig_oas_1m,
        hy_ig_spread,
        hy_ig_spread_1m,
        vts_ratio,
        reason,
    ) = row

    if not isinstance(reason, str):
        raise ValueError(f"reason 值異常: {reason!r}")

    return HyOasState(
        effective_tier=_parse_tier(effective_tier, "effective_tier"),
        raw_tier=_parse_tier(raw_tier, "raw_tier"),
        pending_tier=_parse_optional_tier(pending_tier, "pending_tier"),
        consecutive_breach_days=_parse_non_negative_int(
            consecutive_breach_days, "consecutive_breach_days"
        ),
        hysteresis_locked=_parse_bool_int(hysteresis_locked, "hysteresis_locked"),
        recovery_streak_days=_parse_non_negative_int(
            recovery_streak_days, "recovery_streak_days"
        ),
        last_fred_date=_parse_optional_date(last_fred_date, "last_fred_date"),
        hy_oas=_parse_optional_finite_float(hy_oas, "hy_oas"),
        hy_oas_1m=_parse_optional_finite_float(hy_oas_1m, "hy_oas_1m"),
        ig_oas=_parse_optional_finite_float(ig_oas, "ig_oas"),
        ig_oas_1m=_parse_optional_finite_float(ig_oas_1m, "ig_oas_1m"),
        hy_ig_spread=_parse_optional_finite_float(hy_ig_spread, "hy_ig_spread"),
        hy_ig_spread_1m=_parse_optional_finite_float(
            hy_ig_spread_1m, "hy_ig_spread_1m"
        ),
        vts_ratio=_parse_optional_finite_float(vts_ratio, "vts_ratio"),
        reason=reason,
    )


async def save_hy_oas_state(state: HyOasState) -> None:
    """以單一寫入佇列寫入或覆寫 HY OAS 單例狀態（id = 1）。"""
    last_date = state.last_fred_date
    await execute_write_async(
        "INSERT OR REPLACE INTO hy_oas_state ("
        "id, effective_tier, raw_tier, pending_tier, consecutive_breach_days, "
        "hysteresis_locked, recovery_streak_days, last_fred_date, "
        "hy_oas, hy_oas_1m, ig_oas, ig_oas_1m, "
        "hy_ig_spread, hy_ig_spread_1m, vts_ratio, reason, updated_at"
        ") VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        (
            state.effective_tier,
            state.raw_tier,
            state.pending_tier,
            state.consecutive_breach_days,
            1 if state.hysteresis_locked else 0,
            state.recovery_streak_days,
            None if last_date is None else last_date.isoformat(),
            _sanitize_float(state.hy_oas),
            _sanitize_float(state.hy_oas_1m),
            _sanitize_float(state.ig_oas),
            _sanitize_float(state.ig_oas_1m),
            _sanitize_float(state.hy_ig_spread),
            _sanitize_float(state.hy_ig_spread_1m),
            _sanitize_float(state.vts_ratio),
            state.reason,
        ),
    )
