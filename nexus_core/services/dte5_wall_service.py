"""DTE >= 5 近月 CallWall 的載入器。

呼叫端只應依賴 `load_dte5_call_wall`，日後可改接 edge 計算的牆位而不影響呼叫端。
進場、T+1、CC 賣出與保本鎖改用 `load_entry_call_wall`（加上薄牆判定與短快取）。
任何資料不完整或過期一律回傳 None（fail-closed），不向外拋出例外。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal, Optional

from market_analysis.gex_wall_depth import (
    compute_adv_dollar_20d,
    thin_wall_threshold,
)
from market_analysis.greeks import MIN_IV_THRESHOLD, calculate_greeks
from market_analysis.push_engine.dte5_wall import (
    Dte5Wall,
    call_wall_from_gex,
    select_dte5_expiries,
)
from market_time import ny_tz
from services import market_data_service
from services.bounded_cache import BoundedCache

logger = logging.getLogger(__name__)

# 期權鏈裁減範圍：現價上下 35%
_CHAIN_PRUNE_PCT: float = 0.35
_REQUIRED_COLUMNS: tuple[str, ...] = ("strike", "openInterest", "impliedVolatility")
# 現價以上 OI 中 IV 無效者超過此比例，代表主要部位缺漏，算出的牆位不可信
_MAX_INVALID_IV_OI_RATIO: float = 0.20
# 本模組的 GEX 以「每 1% 價格變動」計；薄牆門檻為 edge 原始尺度（每 100%），比較前須還原
_PER_ONE_PCT: float = 0.01
# 進場／CC 賣出牆位的短快取秒數（短於 5 分鐘 tick：同一輪共用、跨輪重抓）
ENTRY_WALL_CACHE_TTL_SECONDS: float = 240.0
# 現價較快取時下跌超過此比例即重抓（下方可能出現更近的牆）
_CACHE_SPOT_TOLERANCE: float = 0.005
# 單一標的載入時限（至多 4 條期權鏈＋日線），短於快照的 30 秒預算
ENTRY_WALL_LOAD_TIMEOUT_SECONDS: float = 20.0

EntryWallStatus = Literal["OK", "MISSING", "THIN"]
_ENTRY_WALL_GAPS: dict[str, str] = {
    "MISSING": "DTE≥5 CallWall 缺值（fail-closed）",
    "THIN": "DTE≥5 CallWall 為紙牆（GEX 深度不足，fail-closed）",
}


@dataclass(frozen=True)
class EntryWall:
    """進場／CC 賣出可用的 DTE>=5 CallWall；僅 `OK` 帶牆位。"""

    status: EntryWallStatus
    call_wall: Optional[float] = None
    expiries: tuple[date, ...] = ()

    @property
    def gap(self) -> str:
        """牆位不可用的原因；可用時為空字串。"""
        return _ENTRY_WALL_GAPS.get(self.status, "")

    @property
    def basis(self) -> Optional[str]:
        """卡片顯示的牆位基準；無牆位時為 None。"""
        if self.call_wall is None:
            return None
        text = f"DTE≥5 CallWall ${self.call_wall:,.2f}"
        if self.expiries:
            dates = "、".join(expiry.isoformat() for expiry in self.expiries)
            text += f"（彙總到期日 {dates}）"
        return text


# (標的, 交易日) → (載入時刻, 載入時現價, 結果)
_entry_cache: BoundedCache = BoundedCache(max_size=256)
_load_counts: dict[str, int] = {"OK": 0, "MISSING": 0, "THIN": 0}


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
        gex = gamma * oi * 100.0 * spot**2 * _PER_ONE_PCT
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


def is_dte5_wall_effective(wall: Dte5Wall, adv_dollar_20d: float) -> bool:
    """CallWall 是否非紙牆；`wall_gex` 以每 1% 計，須先還原成薄牆門檻的原始尺度。

    所有消費 `Dte5Wall.wall_gex` 的薄牆判定都應經由本函式。
    """
    return wall.wall_gex / _PER_ONE_PCT >= thin_wall_threshold(adv_dollar_20d)


async def _load_entry_wall(symbol: str, spot: float, trade_date: date) -> EntryWall:
    wall = await load_dte5_call_wall(symbol, spot, trade_date)
    if wall is None:
        return EntryWall("MISSING")
    history = await market_data_service.get_history_df(
        symbol, period="1y", interval="1d"
    )
    adv = compute_adv_dollar_20d(history, spot)
    # 成交額未知就無法判定牆體深度：不退回絕對下限門檻
    if adv is None:
        _unavailable(symbol, "缺日均成交額，無法判定牆體深度")
        return EntryWall("MISSING")
    if not is_dte5_wall_effective(wall, adv):
        _unavailable(symbol, f"CallWall {wall.call_wall} GEX 深度不足（紙牆）")
        return EntryWall("THIN")
    return EntryWall("OK", wall.call_wall, wall.expiries)


def _cache_usable(result: EntryWall, loaded_spot: float, spot: float) -> bool:
    """牆位僅在現價仍不高於牆、且未明顯下跌時沿用；失敗結果僅沿用於相近的參考價。

    保本鎖以進場價查詢、進場與 CC 以現價查詢，參考價不同時不得共用失敗結果。
    """
    floor = loaded_spot * (1 - _CACHE_SPOT_TOLERANCE)
    if result.call_wall is None:
        return floor <= spot <= loaded_spot * (1 + _CACHE_SPOT_TOLERANCE)
    return floor <= spot <= result.call_wall


def reset_entry_wall_cache() -> None:
    """清空快取與計數（測試用）。"""
    _entry_cache.clear()
    for status in _load_counts:
        _load_counts[status] = 0


async def load_entry_call_wall(symbol: str, spot: float, trade_date: date) -> EntryWall:
    """進場／CC 賣出用的 DTE>=5 CallWall：缺值、逾時與紙牆皆不帶牆位（fail-closed）。

    結果短快取；每次實際載入記錄累計的成功／缺值／紙牆次數。不向外拋出例外。
    """
    symbol = symbol.upper()
    valid_spot = _positive(spot)
    if valid_spot is None:
        _unavailable(symbol, f"現價無效 ({spot!r})")
        return EntryWall("MISSING")
    key = (symbol, trade_date)
    cached: Optional[tuple[float, float, EntryWall]] = _entry_cache.get(key)
    if cached is not None:
        loaded_at, loaded_spot, result = cached
        if time.monotonic() - loaded_at < ENTRY_WALL_CACHE_TTL_SECONDS and (
            _cache_usable(result, loaded_spot, valid_spot)
        ):
            return result
    try:
        result = await asyncio.wait_for(
            _load_entry_wall(symbol, valid_spot, trade_date),
            timeout=ENTRY_WALL_LOAD_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        _unavailable(symbol, f"載入逾時（{ENTRY_WALL_LOAD_TIMEOUT_SECONDS:.0f} 秒）")
        result = EntryWall("MISSING")
    except Exception as exc:
        _unavailable(symbol, f"載入發生例外: {exc}")
        result = EntryWall("MISSING")
    _entry_cache[key] = (time.monotonic(), valid_spot, result)
    _load_counts[result.status] += 1
    logger.info(
        f"[Dte5Wall] {symbol} 牆位載入 {result.status}｜累計 成功 {_load_counts['OK']}"
        f"／缺值 {_load_counts['MISSING']}／紙牆 {_load_counts['THIN']}"
    )
    return result
