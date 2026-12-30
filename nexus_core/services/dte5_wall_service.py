"""DTE >= 5 近月 CallWall 的載入器。

呼叫端只應依賴 `load_dte5_call_wall`，日後可改接 edge 計算的牆位而不影響呼叫端。
任何資料不完整或過期一律回傳 None（fail-closed），不向外拋出例外。
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import date, datetime
from typing import Any, Optional

from market_analysis.greeks import MIN_IV_THRESHOLD, calculate_greeks
from market_analysis.push_engine.dte5_wall import (
    Dte5Wall,
    call_wall_from_gex,
    select_dte5_expiries,
)
from market_time import ny_tz
from services import market_data_service

logger = logging.getLogger(__name__)

# 期權鏈裁減範圍：現價上下 35%
_CHAIN_PRUNE_PCT: float = 0.35
_REQUIRED_COLUMNS: tuple[str, ...] = ("strike", "openInterest", "impliedVolatility")
# 現價以上 OI 中 IV 無效者超過此比例，代表主要部位缺漏，算出的牆位不可信
_MAX_INVALID_IV_OI_RATIO: float = 0.20


def _positive(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _snapshot_reason(chain: Any, trade_date: date) -> Optional[str]:
    """edge 快照非 `trade_date`（紐約日期）時回傳原因；無 snapshot_ts 則放行。"""
    snapshot_ts = getattr(chain, "snapshot_ts", None)
    if snapshot_ts is None:
        return None
    try:
        snapshot_date = datetime.fromtimestamp(float(snapshot_ts), ny_tz).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return f"快照時間無法解析 ({snapshot_ts!r})"
    if snapshot_date != trade_date:
        return f"快照日期 {snapshot_date} 非交易日 {trade_date}"
    return None


def _valid_iv(value: Any) -> Optional[float]:
    iv = _positive(value)
    return iv if iv is not None and iv > MIN_IV_THRESHOLD else None


def _call_rows(
    calls: Any,
) -> tuple[bool, list[tuple[Optional[float], Optional[float], Optional[float], bool]]]:
    """回傳（是否有報價欄位, [(履約價, OI, 有效 IV, 是否有報價)]）。

    有 bid／ask 欄位時，兩者皆非正的列視為 IV 無效（其 IV 不是由市價反推，常失真）。
    缺欄位的來源無法判斷是否有報價，不據此剔除。
    """
    strikes, open_interest, ivs = (calls[column] for column in _REQUIRED_COLUMNS)
    size = len(calls)
    has_quotes = "bid" in calls.columns and "ask" in calls.columns
    bids = calls["bid"] if has_quotes else [None] * size
    asks = calls["ask"] if has_quotes else [None] * size

    rows = []
    for raw_strike, raw_oi, raw_iv, bid, ask in zip(
        strikes, open_interest, ivs, bids, asks
    ):
        quoted = _positive(bid) is not None or _positive(ask) is not None
        iv = _valid_iv(raw_iv) if quoted or not has_quotes else None
        rows.append((_positive(raw_strike), _positive(raw_oi), iv, quoted))
    return has_quotes, rows


def _quality_reason(
    has_quotes: bool,
    rows: list[tuple[Optional[float], Optional[float], Optional[float], bool]],
    spot: float,
) -> Optional[str]:
    """檢查現價以上且有 OI 的 Call：完全沒有報價或 IV 缺漏過多時回傳原因。"""
    total_oi = 0.0
    invalid_iv_oi = 0.0
    any_quoted = False
    for strike, oi, iv, quoted in rows:
        if strike is None or oi is None or strike < spot:
            continue
        total_oi += oi
        if iv is None:
            invalid_iv_oi += oi
        any_quoted = any_quoted or quoted

    if total_oi <= 0:
        return None
    if has_quotes and not any_quoted:
        return "現價以上的 Call 全無 bid／ask 報價"
    ratio = invalid_iv_oi / total_oi
    if ratio > _MAX_INVALID_IV_OI_RATIO:
        return f"現價以上 {ratio:.0%} 的 Call OI 缺少有效 IV 或報價"
    return None


def _expiry_gex(calls: Any, spot: float, dte: int) -> dict[float, float] | str:
    """單一到期日的各履約價 Call GEX；資料品質不足時回傳原因字串。"""
    has_quotes, rows = _call_rows(calls)
    reason = _quality_reason(has_quotes, rows, spot)
    if reason is not None:
        return reason
    t_years = dte / 365.0
    profile: dict[float, float] = {}
    for strike, oi, iv, _ in rows:
        if strike is None or oi is None or iv is None:
            continue
        gamma = _positive(
            calculate_greeks("call", spot, strike, t_years, iv, 0.0)["gamma"]
        )
        if gamma is None:
            continue
        gex = gamma * oi * 100.0 * spot**2 * 0.01
        profile[strike] = profile.get(strike, 0.0) + gex
    return profile or "沒有 OI 與 IV 有效的 Call 合約"


def _unavailable(symbol: str, reason: str) -> None:
    logger.warning(f"[Dte5Wall] {symbol} 無法取得 DTE>=5 CallWall：{reason}")


async def load_dte5_call_wall(
    symbol: str, spot: float, trade_date: date
) -> Optional[Dte5Wall]:
    """以 DTE 5–45 的前 4 個到期日計算 CallWall；資料不完整或過期回傳 None。"""
    symbol = symbol.upper()
    valid_spot = _positive(spot)
    if valid_spot is None:
        _unavailable(symbol, f"現價無效 ({spot!r})")
        return None
    try:
        all_expiries = await market_data_service.get_all_option_expiries(symbol)
        expiries = select_dte5_expiries(all_expiries or [], trade_date)
        if not expiries:
            _unavailable(symbol, "沒有符合 DTE 範圍的到期日")
            return None

        profile: dict[float, float] = {}
        # 刻意逐一抓取，避免同一標的瞬間佔滿限流閘門
        for expiry in expiries:
            text = expiry.isoformat()
            chain = await market_data_service.get_option_chain(
                symbol, text, prune_pct=_CHAIN_PRUNE_PCT
            )
            if chain is None:
                _unavailable(symbol, f"{text} 期權鏈不可用")
                return None
            calls = chain.calls
            if calls is None or calls.empty:
                _unavailable(symbol, f"{text} Call 期權鏈為空")
                return None
            stale = _snapshot_reason(chain, trade_date)
            if stale is not None:
                _unavailable(symbol, f"{text} {stale}")
                return None
            by_strike = await asyncio.to_thread(
                _expiry_gex, calls, valid_spot, (expiry - trade_date).days
            )
            if isinstance(by_strike, str):
                _unavailable(symbol, f"{text} {by_strike}")
                return None
            for strike, gex in by_strike.items():
                profile[strike] = profile.get(strike, 0.0) + gex
    except Exception as exc:
        _unavailable(symbol, f"取得或計算期權鏈發生例外: {exc}")
        return None

    call_wall = call_wall_from_gex(profile, valid_spot)
    if call_wall is None:
        _unavailable(symbol, "現價以上沒有 Call GEX > 0 的履約價")
        return None
    return Dte5Wall(
        symbol=symbol,
        call_wall=call_wall,
        wall_gex=profile[call_wall],
        spot=valid_spot,
        trade_date=trade_date,
        expiries=expiries,
    )
